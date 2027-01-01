"""Project a fresh model-directory result for a running speech target."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from speechnexus_gateway.domain.asr import AsrExecutionTarget
from speechnexus_gateway.domain.tts import TtsExecutionTarget


@dataclass(frozen=True, slots=True)
class NativeReadinessProbe:
    target: AsrExecutionTarget | TtsExecutionTarget
    served_model: str
    probe_directory: Callable[[], Awaitable[bool]]
    resolve_target: Callable[[], tuple[int, str] | None] | None = None

    async def observe(self) -> dict[str, str | int] | None:
        if not await self.probe_directory():
            return None
        generation = self.target.instance_generation
        binding_revision_id = self.target.binding_revision_id
        if self.resolve_target is not None:
            projected = self.resolve_target()
            if projected is None:
                return None
            generation, binding_revision_id = projected
        return {
            "pool_id": self.target.pool_id,
            "target_node_id": self.target.host_node_id,
            "gateway_id": self.target.gateway_id,
            "instance_id": self.target.instance_id,
            "instance_generation": generation,
            "binding_revision_id": binding_revision_id,
            "served_model": self.served_model,
            "verified_at": datetime.now(UTC).isoformat(),
            "proof_kind": "vllm_gateway_model_directory_v1",
        }
