"""A deployment-issued permit for one exact prepare while its predecessor serves."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from speechnexus_node_controller.domain.intents import (
    InstanceHead,
    MemoryArchitecture,
    NativeRuntimeIdentity,
    RuntimeActionKind,
    RuntimeControlRejectedError,
    RuntimeInstanceIntent,
    RuntimeInstanceIntentRequest,
    RuntimeIntentState,
    require_digest,
    require_identifier,
)
from speechnexus_node_controller.domain.native_evidence import template_digest
from speechnexus_node_controller.domain.payloads import parse_request
from speechnexus_node_controller.domain.templates import ApprovedRuntimeTemplate

_MIB = 1024**2
_MAX_NODE_MEMORY_MIB = 12 * 1024
_MAX_NODE_CPU_M = 2000

ObserveLimits = Callable[
    [RuntimeInstanceIntentRequest, ApprovedRuntimeTemplate, NativeRuntimeIdentity, int, int],
    bool,
]


@dataclass(frozen=True, slots=True)
class VariantHandoff:
    predecessor_prepare_intent_id: str
    predecessor_pod_uid: str
    predecessor_memory_mib: int
    predecessor_cpu_m: int
    node_memory_mib: int
    node_cpu_m: int
    successor_template_digest: str
    successor: RuntimeInstanceIntentRequest

    def __post_init__(self) -> None:
        require_identifier(self.predecessor_prepare_intent_id, "predecessor_prepare_intent_id")
        require_digest(self.successor_template_digest, "successor_template_digest")
        if str(UUID(self.predecessor_pod_uid)) != self.predecessor_pod_uid:
            raise ValueError("the handoff requires the original Kubernetes Pod UID")
        if not all(
            type(value) is int and 0 < value <= ceiling
            for value, ceiling in (
                (self.predecessor_memory_mib, self.node_memory_mib),
                (self.predecessor_cpu_m, self.node_cpu_m),
                (self.node_memory_mib, _MAX_NODE_MEMORY_MIB),
                (self.node_cpu_m, _MAX_NODE_CPU_M),
            )
        ):
            raise ValueError("the handoff needs bounded unified memory and CPU evidence")
        if (
            self.successor.action is not RuntimeActionKind.PREPARE
            or self.successor.intent_id == self.predecessor_prepare_intent_id
            or self.successor.reserved_memory.architecture is not MemoryArchitecture.UNIFIED_MEMORY
        ):
            raise ValueError("the permit must target a separate unified-memory prepare")

    def covers_start(
        self,
        request: RuntimeInstanceIntentRequest,
        template: ApprovedRuntimeTemplate,
        now: datetime,
    ) -> bool:
        cpu = template.initial_cpu_limit_millicores
        memory_bytes = self.predecessor_memory_mib * _MIB
        memory_bytes += request.reserved_memory.peak.unified_memory_bytes
        return (
            request == self.successor
            and now < request.deadline_at
            and template_digest(template) == self.successor_template_digest
            and cpu is not None
            and self.predecessor_cpu_m + cpu <= self.node_cpu_m
            and memory_bytes <= self.node_memory_mib * _MIB
        )

    def covers_predecessor(self, original: RuntimeInstanceIntent, head: InstanceHead) -> bool:
        native = original.native_runtime_identity
        return (
            original.intent_state is RuntimeIntentState.SUCCEEDED
            and original.request.action is RuntimeActionKind.PREPARE
            and original.request.intent_id == self.predecessor_prepare_intent_id
            and original.request.target_node_id == self.successor.target_node_id
            and original.request.instance_id == head.instance_id != self.successor.instance_id
            and original.instance_generation == head.current_generation
            and head.current_generation == head.generation_high_water
            and original.request.fencing_token == head.last_fencing_token
            and head.unresolved_prepare_intent_id is None
            and head.unresolved_stop_intent_id is None
            and native is not None
            and native.sandbox_id == self.predecessor_pod_uid
        )


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate handoff approval field")
    return result


def load_variant_handoff(path: Path) -> VariantHandoff:
    """Load an immutable operator approval, using the controller's request parser."""
    try:
        with path.open("rb") as handle:
            encoded = handle.read(8193)
        if len(encoded) > 8192:
            raise ValueError
        payload = json.loads(encoded, object_pairs_hook=_unique_object)
        if not isinstance(payload, dict) or not isinstance(payload.get("successor"), dict):
            raise ValueError
        payload["successor"] = parse_request(payload["successor"])
        return VariantHandoff(**payload)
    except (OSError, RecursionError, RuntimeControlRejectedError, TypeError, ValueError) as error:
        raise ValueError("invalid SPEECHNEXUS_CONTROLLER_VARIANT_HANDOFF_FILE") from error
