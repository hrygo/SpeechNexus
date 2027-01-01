"""Native credentials scoped to a controlled instance generation.

Only the controller/provisioner holds the root key. Gateways receive the derived
opaque key for their configured target, never the root key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from typing import Final

from speechnexus_node_controller.domain.intents import (
    POOL_IDS,
    RuntimeInstanceIntentRequest,
    UnapprovedRuntimeTemplateError,
    require_identifier,
)
from speechnexus_node_controller.domain.templates import (
    ApprovedRuntimeTemplate,
    EngineAuthKind,
)

_KEY = re.compile(r"[0-9a-f]{64}")
TARGET_KEY_SCOPE_V1: Final = "speechnexus.target-key.v1"
VLLM_API_KEY_SCOPE_V1: Final = "speechnexus.vllm-api-key.v1"
VLLM_API_KEY_SCOPE_V2: Final = "speechnexus.vllm-api-key.v2"


def derive_target_key(
    root_key_hex: str,
    *,
    host_node_id: str,
    gateway_id: str,
    pool_id: str,
    instance_id: str,
) -> str:
    """Tier-1 provisioning derivation: bind the full 4-tuple target identity to a subkey."""
    if type(root_key_hex) is not str or _KEY.fullmatch(root_key_hex) is None:
        raise ValueError("engine authentication requires a 32-byte lowercase hex root key")
    for value in (host_node_id, gateway_id, pool_id, instance_id):
        require_identifier(value, "engine_target")
    target_scope = json.dumps(
        [TARGET_KEY_SCOPE_V1, host_node_id, gateway_id, pool_id, instance_id],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hmac.new(bytes.fromhex(root_key_hex), target_scope, hashlib.sha256).hexdigest()


def derive_generation_api_key(
    target_key_hex: str,
    *,
    instance_generation: int,
    binding_revision_id: str,
) -> str:
    """Tier-2 runtime derivation shared identically by controller and gateway."""
    if type(target_key_hex) is not str or _KEY.fullmatch(target_key_hex) is None:
        raise ValueError("target subkey requires a 32-byte lowercase hex digest")
    require_identifier(binding_revision_id, "binding_revision_id")
    if type(instance_generation) is not int or not 1 <= instance_generation <= 2**63 - 1:
        raise ValueError("invalid native engine credential generation")
    gen_scope = json.dumps(
        [VLLM_API_KEY_SCOPE_V2, instance_generation, binding_revision_id],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hmac.new(bytes.fromhex(target_key_hex), gen_scope, hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class EngineCredentials:
    root_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.root_key) is not str or _KEY.fullmatch(self.root_key) is None:
            raise ValueError("engine authentication requires a 32-byte lowercase hex root key")

    def for_instance(
        self,
        request: RuntimeInstanceIntentRequest,
        *,
        auth_kind: EngineAuthKind = EngineAuthKind.VLLM_API_KEY_V1,
    ) -> str:
        """Fencing stays in the existing DB protocol; this key fences generations."""
        if auth_kind is EngineAuthKind.VLLM_API_KEY_V2:
            return self.for_instance_v2(request)
        return self.for_target(
            host_node_id=request.target_node_id,
            gateway_id=request.gateway_id,
            pool_id=request.pool_id,
            instance_id=request.instance_id,
            instance_generation=request.instance_generation,
            binding_revision_id=request.binding_revision_id,
        )

    def for_instance_v2(self, request: RuntimeInstanceIntentRequest) -> str:
        return self.for_target_v2(
            host_node_id=request.target_node_id,
            gateway_id=request.gateway_id,
            pool_id=request.pool_id,
            instance_id=request.instance_id,
            instance_generation=request.instance_generation,
            binding_revision_id=request.binding_revision_id,
        )

    def target_key_for(
        self,
        *,
        host_node_id: str,
        gateway_id: str,
        pool_id: str,
        instance_id: str,
    ) -> str:
        return derive_target_key(
            self.root_key,
            host_node_id=host_node_id,
            gateway_id=gateway_id,
            pool_id=pool_id,
            instance_id=instance_id,
        )

    def for_target_v2(
        self,
        *,
        host_node_id: str,
        gateway_id: str,
        pool_id: str,
        instance_id: str,
        instance_generation: int,
        binding_revision_id: str,
    ) -> str:
        if pool_id not in POOL_IDS:
            raise ValueError("invalid native engine credential target")
        target_key = self.target_key_for(
            host_node_id=host_node_id,
            gateway_id=gateway_id,
            pool_id=pool_id,
            instance_id=instance_id,
        )
        return derive_generation_api_key(
            target_key,
            instance_generation=instance_generation,
            binding_revision_id=binding_revision_id,
        )

    def for_target(
        self,
        *,
        host_node_id: str,
        gateway_id: str,
        pool_id: str,
        instance_id: str,
        instance_generation: int,
        binding_revision_id: str,
    ) -> str:
        for value in (host_node_id, gateway_id, instance_id, binding_revision_id):
            require_identifier(value, "engine_target")
        if (
            pool_id not in POOL_IDS
            or type(instance_generation) is not int
            or not 1 <= instance_generation <= 2**63 - 1
        ):
            raise ValueError("invalid native engine credential target")
        scope = [
            VLLM_API_KEY_SCOPE_V1,
            host_node_id,
            gateway_id,
            pool_id,
            instance_id,
            instance_generation,
            binding_revision_id,
        ]
        payload = json.dumps(scope, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        return hmac.new(bytes.fromhex(self.root_key), payload, hashlib.sha256).hexdigest()


def engine_environment(
    request: RuntimeInstanceIntentRequest,
    template: ApprovedRuntimeTemplate,
    *,
    node_id: str,
    credentials: EngineCredentials | None,
) -> tuple[tuple[str, str], ...]:
    """The one rule for handing the per-generation native credential to an engine.

    Every runtime driver uses this function, so a template's declared
    authentication means the same thing on the daemon and on the cluster. A node
    that cannot supply the credential refuses the template instead of starting an
    engine that expects authentication but never receives a key.
    """
    if template.engine_auth is EngineAuthKind.NONE:
        return ()
    if request.target_node_id != node_id or credentials is None:
        raise UnapprovedRuntimeTemplateError(
            "native engine authentication is not configured for this node"
        )
    return (("VLLM_API_KEY", credentials.for_instance(request, auth_kind=template.engine_auth)),)
