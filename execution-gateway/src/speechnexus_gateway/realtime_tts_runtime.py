"""Load private engine and builtin voice policy for the realtime TTS lane."""

import json
from dataclasses import dataclass, fields
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.domain.tts import (
    BuiltinVoiceBinding,
    RealtimeTtsExecutionTarget,
    TtsEngineFormat,
    TtsPolicy,
    TtsTask,
)
from speechnexus_gateway.infrastructure.realtime_tts_processor import RealtimeTtsProcessor
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.infrastructure.vllm_tts import (
    VllmTtsEndpoint,
    load_controlled_realtime_tts_endpoint,
)
from speechnexus_gateway.private_deployment import (
    absolute_path,
    explicit_fields,
    nonfinite,
    private_file,
    unique_pairs,
)
from speechnexus_gateway.settings import Settings

_MAX_CONFIG_BYTES = 65536


class _Deployment(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )

    protocol: Literal["realtime_tts_v1"]
    controlled_endpoint_file: str
    tts_policy: dict[str, Any]
    builtin_voice_binding: dict[str, Any]


@dataclass(frozen=True, slots=True, repr=False)
class RealtimeTtsConfiguration:
    endpoint: VllmTtsEndpoint[RealtimeTtsExecutionTarget]
    policy: TtsPolicy
    builtin_voice_binding: BuiltinVoiceBinding

    def build(
        self, ingress: GatewayIngress, ledger: PostgresSubmissionLedger
    ) -> RealtimeTtsProcessor:
        return RealtimeTtsProcessor(
            ingress, ledger, self.endpoint, self.policy, self.builtin_voice_binding
        )


def load_realtime_tts_configuration(settings: Settings) -> RealtimeTtsConfiguration | None:
    """Check the controlled endpoint and its policy before opening the gateway control plane."""
    path = settings.realtime_tts_config_file
    if path is None:
        return None
    try:
        deployment = _Deployment.model_validate(
            json.loads(
                private_file(path, _MAX_CONFIG_BYTES),
                object_pairs_hook=unique_pairs,
                parse_constant=nonfinite,
            )
        )
        values = explicit_fields(deployment.tts_policy, {item.name for item in fields(TtsPolicy)})
        policy = TtsPolicy(
            **{
                **values,
                "task": TtsTask(values["task"]),
                "engine_format": TtsEngineFormat(values["engine_format"]),
            }
        )
        voice = BuiltinVoiceBinding(
            **explicit_fields(
                deployment.builtin_voice_binding,
                {item.name for item in fields(BuiltinVoiceBinding)},
            )
        )
        endpoint = load_controlled_realtime_tts_endpoint(
            absolute_path(deployment.controlled_endpoint_file)
        )
        target = endpoint.execution_target
        if (
            target is None
            or target.host_node_id != settings.node_id
            or target.gateway_id != settings.gateway_id
            or policy.task is not TtsTask.CUSTOM_VOICE
            or policy.engine_format is not TtsEngineFormat.PCM
            or policy.sample_rate_hz != 24_000
            or policy.speed != 1.0
            or policy.voice != voice.native_speaker_id
        ):
            raise ValueError
        return RealtimeTtsConfiguration(endpoint, policy, voice)
    except OSError, TypeError, ValueError, KeyError, RecursionError:
        raise ValueError(
            "invalid gateway realtime TTS configuration; "
            "check SPEECHNEXUS_GATEWAY_REALTIME_TTS_CONFIG_FILE"
        ) from None
