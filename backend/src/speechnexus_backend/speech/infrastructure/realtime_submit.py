"""Project the original realtime reservation into private Gateway prepare requests."""

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from speechnexus_contracts.execution import parse
from speechnexus_contracts.execution_models import SubmitExecutionRequest

from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_TASK_KIND,
    RealtimeStreamHandoff,
    RealtimeStreamStage,
    SessionPlan,
    SessionUnavailableError,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def build_realtime_submit_requests(
    handoff: RealtimeStreamHandoff,
) -> tuple[SubmitExecutionRequest, ...]:
    """Build and validate every required stage before handing any off to transport."""
    try:
        session_command = json.loads(handoff.command_document)
        if session_command["task_kind"] != REALTIME_DUPLEX_TASK_KIND:
            return _component_submits(handoff, session_command)
        (asr, tts) = (session_command["components"][kind] for kind in ("asr", "tts"))
        if (asr["task_kind"], tts["task_kind"]) != ("asr_realtime", "tts_realtime"):
            raise ValueError
        return tuple(
            request
            for component, is_tts in ((asr, False), (tts, True))
            for request in _component_submits(
                replace(
                    handoff,
                    binding_revision_id=component["binding_revision_id"],
                    stages=tuple(
                        stage
                        for stage in handoff.stages
                        if (stage.stage_role == "tts_talker") == is_tts
                    ),
                ),
                component,
            )
        )
    except KeyError, TypeError, ValueError, OverflowError, RecursionError:
        raise SessionUnavailableError from None


def _component_submits(
    handoff: RealtimeStreamHandoff, session_command: dict[str, Any]
) -> tuple[SubmitExecutionRequest, ...]:
    if session_command["task_kind"] == "tts_realtime":
        return (_tts_submit(handoff, session_command),)
    if not handoff.stages or session_command["task_kind"] != "asr_realtime":
        raise ValueError
    asr = json.loads(handoff.effective_configuration_document)["parameters"]["asr"]
    # Keyword expansion rejects conflicts with the fixed ASR v1 command settings.
    parameters = dict(
        **asr,
        prompt=None,
        temperature=0,
        response_format="json",
        timestamp_granularities=[],
    )
    parameters.setdefault("vocabulary_set_revision", None)
    return tuple(_stage_submit(handoff, stage, parameters) for stage in handoff.stages)


def build_realtime_tts_command(
    plan: SessionPlan, connection_id: str, stream_epoch: int
) -> dict[str, Any]:
    """Freeze the effective TTS command before the admission commits."""
    if not plan.supports_public_tts:
        raise ValueError("Invalid realtime TTS plan")
    return {
        "schema_version": "1.0.0",
        "kind": "tts",
        "task_kind": "tts_realtime",
        "stage_role": "tts_talker",
        "resources": {
            "voice": deepcopy(plan.effective_configuration["voice"]),
            "voice_kind": "builtin",
            "voice_material": None,
            "vocabulary": [],
            "vocabulary_source": None,
            "pronunciation": [],
            "pronunciation_source": None,
        },
        "text": None,
        "text_stream": {"stream_id": connection_id, "stream_epoch": stream_epoch},
        "parameters": dict(
            **deepcopy(plan.effective_configuration["parameters"]["tts"]), response_format="pcm"
        ),
    }


def _tts_submit(
    handoff: RealtimeStreamHandoff, session_command: dict[str, Any]
) -> SubmitExecutionRequest:
    (stage,) = handoff.stages
    if stage.stage_role != "tts_talker" or handoff.submit_command_document is None:
        raise ValueError
    limits = json.loads(handoff.limits_document)
    return _submit(
        handoff,
        stage,
        json.loads(handoff.submit_command_document),
        voice_revision_id=session_command["voice_revision_id"],
        max_output_audio_ms=limits["max_output_audio_ms"],
        sample_rate_hz=session_command["output"]["sample_rate_hz"],
    )


def _stage_submit(
    handoff: RealtimeStreamHandoff,
    stage: RealtimeStreamStage,
    parameters: dict[str, Any],
) -> SubmitExecutionRequest:
    command = {
        "schema_version": "1.0.0",
        "kind": "asr",
        "task_kind": "asr_realtime",
        "stage_role": stage.stage_role,
        "resources": {
            "voice": None,
            "voice_kind": None,
            "voice_material": None,
            "vocabulary": [],
            "vocabulary_source": None,
            "pronunciation": [],
            "pronunciation_source": None,
        },
        "audio": {"stream_id": handoff.connection_id, "stream_epoch": handoff.stream_epoch},
        "parameters": deepcopy(parameters),
    }
    return _submit(handoff, stage, command)


def _submit(
    handoff: RealtimeStreamHandoff,
    stage: RealtimeStreamStage,
    command: dict[str, Any],
    *,
    voice_revision_id: str | None = None,
    max_output_audio_ms: int | None = None,
    sample_rate_hz: int | None = None,
) -> SubmitExecutionRequest:
    lease_prefix = "lease-"
    lease_suffix = stage.lease_id.removeprefix(lease_prefix)
    if not lease_suffix or lease_suffix == stage.lease_id:
        raise ValueError
    deadline = _EPOCH + timedelta(microseconds=stage.deadline_at_us)
    return parse(
        "SubmitExecutionRequest",
        {
            "submit_intent_id": "submit-" + lease_suffix,
            "lease_id": stage.lease_id,
            "operation_id": handoff.operation_id,
            "attempt_id": handoff.attempt_id,
            "stage_id": stage.stage_id,
            "workspace_id": handoff.workspace_id,
            "pool_id": stage.pool_id,
            "host_node_id": stage.host_node_id,
            "gateway_id": stage.gateway_id,
            "instance_id": stage.instance_id,
            "instance_generation": stage.instance_generation,
            "binding_revision_id": handoff.binding_revision_id,
            "policy_revision_id": handoff.policy_revision_id,
            "voice_revision_id": voice_revision_id,
            "fencing_token": stage.fencing_token,
            "command_digest": canonical_digest(command),
            "command": command,
            "deadline_at": deadline.isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "max_output_audio_ms": max_output_audio_ms,
            "sample_rate_hz": sample_rate_hz,
        },
    )
