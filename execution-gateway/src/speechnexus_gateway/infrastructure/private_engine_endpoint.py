"""Fixed private deployment-network engine endpoint shared by speech adapters."""

from __future__ import annotations

import contextvars
import ipaddress
import json
import os
import re
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from speechnexus_gateway.application.generation_projector import (
    LedgerGenerationProjector,
    ProjectedInstanceGeneration,
)

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_CONFIG_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_CONTROLLED_FIELDS_V1 = {"protocol", "target", "address", "port", "served_model", "bearer_token"}
_CONTROLLED_FIELDS_V2 = {"protocol", "target", "address", "port", "served_model"}
_SUPPORTED_PROTOCOLS = frozenset({"vllm_api_key_v1", "vllm_api_key_v2"})
_MAX_INT64 = 2**63 - 1

#: The deployment declares the addresses this hop may use. Undeclared means "the
#: local hop only": today's chain is gateway -> host loopback (the port shim), so a
#: Pod IP, a ClusterIP or any other host in the endpoint file must fail startup
#: instead of silently re-pointing the engine path. A deployment that really dials
#: the Service directly declares its ClusterIP here.
ENGINE_ALLOWED_ADDRESSES_ENV = "SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES"
_DEFAULT_ALLOWED_ADDRESSES = frozenset({"127.0.0.1", "::1"})

_PROJECTOR_LOCK = threading.Lock()
_ENDPOINT_PROJECTORS: dict[int, tuple[PrivateEngineEndpoint, LedgerGenerationProjector]] = {}
_ACTIVE_PROJECTIONS: contextvars.ContextVar[tuple[tuple[int, ProjectedInstanceGeneration], ...]] = (
    contextvars.ContextVar("_ACTIVE_PROJECTIONS", default=())
)


def bind_endpoint_projector(
    endpoint: PrivateEngineEndpoint, projector: LedgerGenerationProjector
) -> None:
    """Attach the live ``LedgerGenerationProjector`` to a ``vllm_api_key_v2`` endpoint."""
    with _PROJECTOR_LOCK:
        _ENDPOINT_PROJECTORS[id(endpoint)] = (endpoint, projector)


def unbind_endpoint_projector(endpoint: PrivateEngineEndpoint) -> None:
    """Detach any bound projector from ``endpoint`` during lifespan shutdown."""
    with _PROJECTOR_LOCK:
        entry = _ENDPOINT_PROJECTORS.get(id(endpoint))
        if entry is not None and entry[0] is endpoint:
            _ENDPOINT_PROJECTORS.pop(id(endpoint), None)


def bound_endpoint_projector(
    endpoint: PrivateEngineEndpoint,
) -> LedgerGenerationProjector | None:
    """Return the ``LedgerGenerationProjector`` bound to ``endpoint``, if any."""
    with _PROJECTOR_LOCK:
        entry = _ENDPOINT_PROJECTORS.get(id(endpoint))
        if entry is not None and entry[0] is endpoint:
            return entry[1]
    return None


def _record_context_projection(
    endpoint: PrivateEngineEndpoint, projected: ProjectedInstanceGeneration
) -> None:
    key = id(endpoint)
    current = tuple(item for item in _ACTIVE_PROJECTIONS.get() if item[0] != key)
    _ACTIVE_PROJECTIONS.set((*current, (key, projected)))


def _context_projection(
    endpoint: PrivateEngineEndpoint,
) -> ProjectedInstanceGeneration | None:
    key = id(endpoint)
    for item_key, projected in reversed(_ACTIVE_PROJECTIONS.get()):
        if item_key == key:
            return projected
    return None


def allowed_engine_addresses() -> frozenset[str]:
    """The declared address set, or the loopback-only default.

    One definition point: the startup check below and every reader ask this function
    rather than comparing against a literal in two places.
    """
    raw = os.environ.get(ENGINE_ALLOWED_ADDRESSES_ENV, "")
    declared = {part.strip() for part in raw.split(",") if part.strip()}
    return frozenset(declared) if declared else _DEFAULT_ALLOWED_ADDRESSES


def require_allowed_engine_address(
    address: object, *, allowed: frozenset[str] | None = None
) -> str:
    """The address the deployment allows for the engine hop, or a named refusal.

    The refusal names the value and the permitted set so the operator has an exit
    that does not depend on this process: edit the rendered endpoint file or declare
    the address in ``SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES`` and start again.
    """
    permitted = allowed_engine_addresses() if allowed is None else allowed
    if not isinstance(address, str) or address not in permitted:
        raise ValueError(
            f"engine endpoint address {address!r} is not in the deployment's allowed set "
            f"{sorted(permitted)}; edit the rendered endpoint file or declare it in "
            f"{ENGINE_ALLOWED_ADDRESSES_ENV}"
        )
    return address


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _nonfinite(_: str) -> Any:
    raise ValueError


@dataclass(frozen=True, slots=True)
class ControlledEndpointDescriptor:
    """One private descriptor; the caller still validates its own target shape."""

    address: str = field(repr=False)
    port: int
    served_model: str = field(repr=False)
    bearer_token: str | None = field(repr=False)
    target: dict[str, Any]
    protocol: str = "vllm_api_key_v1"


def load_controlled_endpoint_descriptor(
    path: Path, *, require_owner: bool = False
) -> ControlledEndpointDescriptor:
    """Read one private, bounded deployment descriptor with optional owner verification."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_mode & 0o077
                or (require_owner and metadata.st_uid != os.getuid())
            ):
                raise ValueError
            payload = source.read(16385)
        if len(payload) > 16384:
            raise ValueError
        document = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=_nonfinite)
        if not isinstance(document, dict):
            raise ValueError
        protocol = document.get("protocol")
        if protocol not in _SUPPORTED_PROTOCOLS or not isinstance(document.get("target"), dict):
            raise ValueError
        raw_target = dict(document["target"])
        if protocol == "vllm_api_key_v1":
            if set(document) != _CONTROLLED_FIELDS_V1:
                raise ValueError
            bearer_token: str | None = document["bearer_token"]
        else:
            if set(document) != _CONTROLLED_FIELDS_V2:
                raise ValueError
            bearer_token = None
            raw_gen = raw_target.get("instance_generation")
            if raw_gen is None:
                raw_target["instance_generation"] = 1
            elif type(raw_gen) is not int or not 1 <= raw_gen <= _MAX_INT64:
                raise ValueError
        return ControlledEndpointDescriptor(
            address=document["address"],
            port=document["port"],
            served_model=document["served_model"],
            bearer_token=bearer_token,
            target=raw_target,
            protocol=protocol,
        )
    except OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError:
        raise ValueError("invalid private controlled engine deployment descriptor") from None


@dataclass(frozen=True, slots=True)
class PrivateEngineEndpoint:
    """A configured private IP literal, port and frozen served-model identity.

    The address is never derived from a request, environment proxy or redirect,
    so an adapter cannot be pointed at an arbitrary host by caller input.
    """

    address: str = field(repr=False)
    port: int
    served_model: str = field(repr=False)
    binding_revision_id: str
    bearer_token: str | None = field(default=None, repr=False)
    auth_protocol: str = "vllm_api_key_v1"

    def __post_init__(self) -> None:
        if type(self.address) is not str:
            raise ValueError("engine endpoint must use a configured private IP literal")
        try:
            address = ipaddress.ip_address(self.address)
        except ValueError:
            raise ValueError("engine endpoint must use a configured private IP literal") from None
        require_allowed_engine_address(self.address)
        if not (
            address.is_loopback
            or (
                address.is_private
                and not address.is_unspecified
                and not address.is_multicast
                and not address.is_link_local
                and not address.is_reserved
            )
        ):
            raise ValueError("engine endpoint must remain on the configured deployment network")
        if (
            self.auth_protocol not in _SUPPORTED_PROTOCOLS
            or (self.auth_protocol == "vllm_api_key_v2" and self.bearer_token is not None)
            or type(self.port) is not int
            or not 1 <= self.port <= 65535
            or type(self.served_model) is not str
            or _IDENTIFIER.fullmatch(self.served_model) is None
            or type(self.binding_revision_id) is not str
            or _CONFIG_REVISION.fullmatch(self.binding_revision_id) is None
            or (
                self.bearer_token is not None
                and (
                    type(self.bearer_token) is not str
                    or not 1 <= len(self.bearer_token) <= 4096
                    or any(not 33 <= ord(char) <= 126 for char in self.bearer_token)
                )
            )
        ):
            raise ValueError("invalid configured engine endpoint")

    @property
    def base_url(self) -> str:
        address = f"[{self.address}]" if ":" in self.address else self.address
        return f"http://{address}:{self.port}"

    def _target_instance_id(self) -> str | None:
        target = getattr(self, "execution_target", None)
        instance_id = getattr(target, "instance_id", None)
        return instance_id if isinstance(instance_id, str) else None

    def effective_binding_revision_id(self) -> str:
        """Return the projected ledger binding revision in v2 mode, or static binding in v1."""
        if self.auth_protocol != "vllm_api_key_v2":
            return self.binding_revision_id
        active = _context_projection(self)
        if active is not None:
            return active.binding_revision_id
        projector = bound_endpoint_projector(self)
        instance_id = self._target_instance_id()
        if projector is None or instance_id is None:
            return self.binding_revision_id
        return projector.project_current(instance_id).binding_revision_id

    def current_projected_target_pair(self) -> tuple[int, str] | None:
        """Return ``(instance_generation, binding_revision_id)`` for live readiness/evidence."""
        target = getattr(self, "execution_target", None)
        if target is None:
            return None
        if self.auth_protocol != "vllm_api_key_v2":
            return int(target.instance_generation), str(target.binding_revision_id)
        projector = bound_endpoint_projector(self)
        instance_id = self._target_instance_id()
        if projector is None or instance_id is None:
            return None
        projected = projector.project_current(instance_id)
        return projected.instance_generation, projected.binding_revision_id

    def validate_projected_target(self, configured_target: Any, admitted_target: Any) -> None:
        """Verify ``admitted_target`` against static v1 config or v2 ledger projection."""
        if configured_target is None or type(configured_target) is not type(admitted_target):
            raise ValueError("configured native target does not match the admitted target")
        if self.auth_protocol == "vllm_api_key_v1":
            if configured_target != admitted_target:
                raise ValueError("configured native generation does not match the admitted target")
            return
        if (
            configured_target.host_node_id,
            configured_target.gateway_id,
            configured_target.pool_id,
            configured_target.instance_id,
        ) != (
            admitted_target.host_node_id,
            admitted_target.gateway_id,
            admitted_target.pool_id,
            admitted_target.instance_id,
        ):
            raise ValueError("configured placement does not match the admitted target")
        projector = bound_endpoint_projector(self)
        if projector is None:
            raise ValueError("vllm_api_key_v2 endpoint has no bound generation projector")
        try:
            projected = projector.verify_and_project(
                admitted_target.instance_id,
                requested_generation=admitted_target.instance_generation,
                requested_binding_revision_id=admitted_target.binding_revision_id,
            )
        except Exception:
            raise ValueError(
                "projected native generation does not match the admitted target"
            ) from None
        _record_context_projection(self, projected)

    def resolve_outbound_auth(
        self, *, use_context: bool = True
    ) -> tuple[str | None, str | None, int | None]:
        """Return ``(primary_bearer_token, fallback_bearer_token, instance_generation)``."""
        if self.auth_protocol == "vllm_api_key_v1":
            target = getattr(self, "execution_target", None)
            gen = None if target is None else int(target.instance_generation)
            return self.bearer_token, None, gen
        if use_context and (active := _context_projection(self)) is not None:
            return (
                active.bearer_token,
                active.fallback_bearer_token,
                active.instance_generation,
            )
        projector = bound_endpoint_projector(self)
        instance_id = self._target_instance_id()
        if projector is None or instance_id is None:
            return None, None, None
        projected = projector.project_current(instance_id)
        return (
            projected.bearer_token,
            projected.fallback_bearer_token,
            projected.instance_generation,
        )

    def remember_previous_slot(self, instance_generation: int | None) -> None:
        """Record that ``instance_generation`` authenticated using the ``previous`` key slot."""
        if self.auth_protocol != "vllm_api_key_v2" or instance_generation is None:
            return
        projector = bound_endpoint_projector(self)
        instance_id = self._target_instance_id()
        if projector is not None and instance_id is not None:
            projector.remember_previous_slot(instance_id, instance_generation)
