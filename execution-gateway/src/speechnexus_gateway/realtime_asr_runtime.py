"""Load the opt-in native endpoint for the admitted realtime ASR lane."""

from dataclasses import fields

from speechnexus_gateway.domain.asr import RealtimeAsrExecutionTarget
from speechnexus_gateway.domain.realtime_stream import RealtimeAsrStageRole
from speechnexus_gateway.infrastructure.private_engine_endpoint import (
    load_controlled_endpoint_descriptor,
)
from speechnexus_gateway.infrastructure.vllm_asr import VllmAsrEndpoint
from speechnexus_gateway.private_deployment import explicit_fields
from speechnexus_gateway.settings import Settings


def load_realtime_asr_configuration(
    settings: Settings, *, stage_role: RealtimeAsrStageRole = "asr_review"
) -> VllmAsrEndpoint | None:
    """Snapshot the private endpoint for one role before acquiring runtime resources."""
    if stage_role == "asr_preview":
        path = settings.realtime_asr_preview_endpoint_file
        key = "SPEECHNEXUS_GATEWAY_REALTIME_ASR_PREVIEW_ENDPOINT_FILE"
    else:
        path = settings.realtime_asr_endpoint_file
        key = "SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE"
    if path is None:
        return None
    try:
        descriptor = load_controlled_endpoint_descriptor(path, require_owner=True)
        target = RealtimeAsrExecutionTarget(
            **explicit_fields(
                descriptor.target, {item.name for item in fields(RealtimeAsrExecutionTarget)}
            )
        )
        if target.host_node_id != settings.node_id or target.gateway_id != settings.gateway_id:
            raise ValueError
        return VllmAsrEndpoint(
            address=descriptor.address,
            port=descriptor.port,
            served_model=descriptor.served_model,
            binding_revision_id=target.binding_revision_id,
            bearer_token=descriptor.bearer_token,
            auth_protocol=descriptor.protocol,
            execution_target=target,
            require_correlation_echo=True,
        )
    except TypeError, ValueError:
        raise ValueError(
            f"invalid gateway realtime ASR endpoint configuration; check {key}"
        ) from None
