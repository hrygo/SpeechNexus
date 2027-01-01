"""Per-instance Tier-2 HMAC-SHA256 credential derivation and rotation slots (WS-4 / S2.1).

Security invariant: the execution gateway NEVER holds or accepts a node root key
or node-wide credential. Provisioning injects only per-instance target subkeys
(``target_key_hex``) bound to ``(host_node_id, gateway_id, pool_id, instance_id)``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

_HEX_KEY_32B: Final = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER: Final = re.compile(r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$")
_BINDING_REVISION: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_MAX_INT64: Final = 2**63 - 1
_MAX_KEYS_FILE_BYTES: Final = 64 * 1024
VLLM_API_KEY_SCOPE_V2: Final = "speechnexus.vllm-api-key.v2"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _nonfinite(_: str) -> Any:
    raise ValueError("nonfinite JSON constant")


def _require_hex_key(value: object, *, label: str) -> str:
    if type(value) is not str or _HEX_KEY_32B.fullmatch(value) is None:
        raise ValueError(f"{label} must be a 32-byte lowercase hex key")
    return value


def _require_instance_id(value: object) -> str:
    if type(value) is not str or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError("instance_id must match the canonical identifier domain")
    return value


def _require_binding_revision_id(value: object) -> str:
    if type(value) is not str or _BINDING_REVISION.fullmatch(value) is None:
        raise ValueError("binding_revision_id must match the configuration revision domain")
    return value


def _require_generation(value: object) -> int:
    if type(value) is not int or not 1 <= value <= _MAX_INT64:
        raise ValueError("instance_generation must be a positive 64-bit integer")
    return value


def _require_bearer_token(value: object) -> str:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 4096
        or any(not 33 <= ord(ch) <= 126 for ch in value)
    ):
        raise ValueError("pinned bearer_token must be printable ASCII without whitespace")
    return value


def derive_generation_api_key(
    target_key_hex: str,
    *,
    instance_generation: int,
    binding_revision_id: str,
) -> str:
    """Tier-2 HMAC-SHA256 derivation over ``['speechnexus.vllm-api-key.v2', gen, binding]``."""
    checked_key = _require_hex_key(target_key_hex, label="target_key_hex")
    checked_gen = _require_generation(instance_generation)
    checked_binding = _require_binding_revision_id(binding_revision_id)
    gen_scope = json.dumps(
        [VLLM_API_KEY_SCOPE_V2, checked_gen, checked_binding],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hmac.new(bytes.fromhex(checked_key), gen_scope, hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class TargetKeySlot:
    """Current and optional previous target subkeys for zero-downtime root-key rotation."""

    current: str = field(repr=False)
    previous: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _require_hex_key(self.current, label="current target key")
        if self.previous is not None:
            _require_hex_key(self.previous, label="previous target key")

    def derive_current(self, *, instance_generation: int, binding_revision_id: str) -> str:
        return derive_generation_api_key(
            self.current,
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
        )

    def derive_previous(self, *, instance_generation: int, binding_revision_id: str) -> str | None:
        if self.previous is None or self.previous == self.current:
            return None
        return derive_generation_api_key(
            self.previous,
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
        )

    def derive_pair(
        self,
        *,
        instance_generation: int,
        binding_revision_id: str,
        prefer_previous: bool = False,
    ) -> tuple[str, str | None]:
        """Return ``(primary_token, fallback_token)`` for a generation."""
        current_token = self.derive_current(
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
        )
        previous_token = self.derive_previous(
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
        )
        if prefer_previous and previous_token is not None:
            return previous_token, current_token
        return current_token, previous_token


@dataclass(frozen=True, slots=True)
class PinnedGenerationEntry:
    """Operator emergency pin for pre-filter and outbound engine auth ONLY.

    Never bypasses ``sn_gateway``'s write-transaction barriers on
    ``gateway_binding_barrier``, ``runtime_readiness_voids``, or ``runtime_instance_heads``.
    """

    instance_id: str
    instance_generation: int
    binding_revision_id: str
    bearer_token: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _require_instance_id(self.instance_id)
        _require_generation(self.instance_generation)
        _require_binding_revision_id(self.binding_revision_id)
        if self.bearer_token is not None:
            _require_bearer_token(self.bearer_token)


def parse_pinned_generation_overrides(
    raw: str | None,
) -> dict[str, PinnedGenerationEntry]:
    """Parse ``SPEECHNEXUS_GATEWAY_PINNED_GENERATION_OVERRIDE`` JSON mapping."""
    if raw is None or not raw.strip():
        return {}
    try:
        document = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_nonfinite)
    except ValueError, TypeError, RecursionError:
        raise ValueError(
            "SPEECHNEXUS_GATEWAY_PINNED_GENERATION_OVERRIDE must be a valid JSON object"
        ) from None
    if not isinstance(document, dict) or not document:
        raise ValueError(
            "SPEECHNEXUS_GATEWAY_PINNED_GENERATION_OVERRIDE must be a non-empty JSON mapping"
        )
    entries: dict[str, PinnedGenerationEntry] = {}
    for raw_instance_id, spec in document.items():
        instance_id = _require_instance_id(raw_instance_id)
        if not isinstance(spec, dict):
            raise ValueError(
                f"pinned override for {instance_id!r} must be an object naming generation "
                "and binding_revision_id"
            )
        allowed_keys = {
            "instance_generation",
            "generation",
            "binding_revision_id",
            "bearer_token",
        }
        if not set(spec) <= allowed_keys or (
            "instance_generation" in spec and "generation" in spec
        ):
            raise ValueError(f"pinned override for {instance_id!r} contains unsupported fields")
        generation_raw = (
            spec["instance_generation"] if "instance_generation" in spec else spec.get("generation")
        )
        binding_raw = spec.get("binding_revision_id")
        token_raw = spec.get("bearer_token")
        entries[instance_id] = PinnedGenerationEntry(
            instance_id=instance_id,
            instance_generation=_require_generation(generation_raw),
            binding_revision_id=_require_binding_revision_id(binding_raw),
            bearer_token=None if token_raw is None else _require_bearer_token(token_raw),
        )
    return entries


def _parse_slot_entry(raw_value: object, *, instance_id: str) -> TargetKeySlot:
    if isinstance(raw_value, str):
        return TargetKeySlot(current=raw_value)
    if isinstance(raw_value, dict):
        if not {"current"} <= set(raw_value) <= {"current", "previous"}:
            raise ValueError(
                f"target key entry for {instance_id!r} must declare 'current' "
                "and optional 'previous'"
            )
        previous = raw_value.get("previous")
        return TargetKeySlot(
            current=raw_value["current"],
            previous=None if previous is None else previous,
        )
    raise ValueError(
        f"target key entry for {instance_id!r} must be a hex key string or {{current, previous}}"
    )


def load_target_key_slots_file(path: Path) -> dict[str, TargetKeySlot]:
    """Read private ``SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE`` JSON mapping."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                raise ValueError("instance target keys file must be a private regular file")
            payload = handle.read(_MAX_KEYS_FILE_BYTES + 1)
        if not 0 < len(payload) <= _MAX_KEYS_FILE_BYTES:
            raise ValueError("instance target keys file exceeds the 64 KiB bound")
        document = json.loads(
            payload.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_nonfinite,
        )
    except OSError, UnicodeError, ValueError, TypeError, RecursionError:
        raise ValueError(
            "invalid SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE; "
            "require a mode-0600 JSON mapping"
        ) from None
    if not isinstance(document, dict) or not document:
        raise ValueError(
            "SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE must map at least one instance_id"
        )
    slots: dict[str, TargetKeySlot] = {}
    for raw_instance_id, raw_slot in document.items():
        instance_id = _require_instance_id(raw_instance_id)
        slots[instance_id] = _parse_slot_entry(raw_slot, instance_id=instance_id)
    return slots


class TargetKeyRing:
    """In-memory per-instance target subkey registry with dual-slot rotation memory."""

    def __init__(
        self,
        slots: Mapping[str, TargetKeySlot] | None = None,
        *,
        default_single_key: str | None = None,
    ) -> None:
        self._slots: dict[str, TargetKeySlot] = dict(slots or {})
        for instance_id, slot in self._slots.items():
            _require_instance_id(instance_id)
            if not isinstance(slot, TargetKeySlot):
                raise ValueError("slots must hold TargetKeySlot values")
        self._default_slot: TargetKeySlot | None = (
            None if default_single_key is None else TargetKeySlot(current=default_single_key)
        )
        self._lock = threading.Lock()
        self._previous_slot_generations: set[tuple[str, int]] = set()
        self._bound_single_key_instance: str | None = None

    def has_key_for(self, instance_id: str) -> bool:
        _require_instance_id(instance_id)
        if instance_id in self._slots:
            return True
        if self._default_slot is None:
            return False
        with self._lock:
            return self._bound_single_key_instance in {None, instance_id}

    def slot_for(self, instance_id: str) -> TargetKeySlot:
        _require_instance_id(instance_id)
        slot = self._slots.get(instance_id)
        if slot is not None:
            return slot
        if self._default_slot is not None:
            with self._lock:
                if self._bound_single_key_instance not in {None, instance_id}:
                    raise ValueError(
                        "SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEY is single-instance only; "
                        "use SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE for multiple instances"
                    )
                self._bound_single_key_instance = instance_id
            return self._default_slot
        raise ValueError(f"no target subkey configured for instance {instance_id!r}")

    def remember_previous_slot(self, instance_id: str, instance_generation: int) -> None:
        """Record that ``(instance_id, instance_generation)`` authenticated via ``previous``."""
        _require_instance_id(instance_id)
        _require_generation(instance_generation)
        slot = self.slot_for(instance_id)
        if slot.previous is None:
            return
        with self._lock:
            self._previous_slot_generations.add((instance_id, instance_generation))

    def prefers_previous_slot(self, instance_id: str, instance_generation: int) -> bool:
        with self._lock:
            return (instance_id, instance_generation) in self._previous_slot_generations

    def derive_tokens(
        self,
        instance_id: str,
        *,
        instance_generation: int,
        binding_revision_id: str,
    ) -> tuple[str, str | None]:
        """Derive ``(primary_token, fallback_token)`` for ``(instance_id, gen, binding)``."""
        slot = self.slot_for(instance_id)
        prefer_prev = self.prefers_previous_slot(instance_id, instance_generation)
        return slot.derive_pair(
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
            prefer_previous=prefer_prev,
        )
