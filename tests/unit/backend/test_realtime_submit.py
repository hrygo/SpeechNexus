import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
import rfc8785
from speechnexus_contracts.execution_canonical import effective_execution_request

from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeStreamHandoff,
    RealtimeStreamStage,
    SessionUnavailableError,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_portable_sql.clock import to_epoch_us

_DEADLINE = datetime(2026, 12, 2, 12, microsecond=123457, tzinfo=UTC)
_ASR = {
    "language": "zh",
    "turn_detection": {"mode": "manual", "silence_duration_ms": 300},
    "finalization": "full_segment",
    "preview_interval_ms": 550,
    "max_segment_ms": 10_000,
    "rollback_tokens": 0,
    "final_deadline_ms": 7100,
    "auxiliary_deadline_ms": 800,
    "alignment": "off",
    "diarization": "off",
}


def _handoff(asr: dict[str, Any]) -> RealtimeStreamHandoff:
    stages = (
        RealtimeStreamStage(
            stage_id="stage-preview",
            stage_role="asr_preview",
            lease_id="lease-" + "1" * 64,
            pool_id="asr-realtime",
            host_node_id="node-preview",
            gateway_id="gateway-preview",
            instance_id="instance-preview",
            instance_generation=5,
            fencing_token=7,
            deadline_at_us=to_epoch_us(_DEADLINE),
        ),
        RealtimeStreamStage(
            stage_id="stage-review",
            stage_role="asr_review",
            lease_id="lease-" + "2" * 64,
            pool_id="asr-realtime",
            host_node_id="node-review",
            gateway_id="gateway-review",
            instance_id="instance-review",
            instance_generation=9,
            fencing_token=7,
            deadline_at_us=to_epoch_us(_DEADLINE),
        ),
    )
    return RealtimeStreamHandoff(
        deployment_id="deployment",
        workspace_id="workspace",
        session_id="session",
        connection_id="connection",
        stream_epoch=1,
        operation_id="operation",
        attempt_id="attempt",
        binding_revision_id="binding-revision",
        policy_revision_id="policy-revision",
        stages=stages,
        effective_configuration_document=rfc8785.dumps({"parameters": {"asr": asr}}).decode(),
        limits_document="{}",
        command_document='{"task_kind":"asr_realtime"}',
    )


def test_submit_carries_the_original_stage_fence_and_frozen_stream() -> None:
    handoff = _handoff(_ASR)
    requests = build_realtime_submit_requests(handoff)
    assert len(requests) == len(handoff.stages)
    assert requests == build_realtime_submit_requests(handoff)

    for stage, request in zip(handoff.stages, requests, strict=True):
        command = request["command"]
        assert command["kind"] == "asr"
        assert command["task_kind"] == "asr_realtime"
        assert command["stage_role"] == stage.stage_role
        assert command["audio"] == {"stream_id": "connection", "stream_epoch": 1}
        assert command["parameters"] == {
            **_ASR,
            "vocabulary_set_revision": None,
            "prompt": None,
            "temperature": 0,
            "response_format": "json",
            "timestamp_granularities": [],
        }
        assert command["resources"] == {
            "voice": None,
            "voice_kind": None,
            "voice_material": None,
            "vocabulary": [],
            "vocabulary_source": None,
            "pronunciation": [],
            "pronunciation_source": None,
        }
        assert request["submit_intent_id"] == stage.lease_id.replace("lease-", "submit-", 1)
        assert request["lease_id"] == stage.lease_id
        assert request["stage_id"] == stage.stage_id
        assert request["instance_id"] == stage.instance_id
        assert request["instance_generation"] == stage.instance_generation
        assert request["fencing_token"] == stage.fencing_token
        assert request["pool_id"] == stage.pool_id
        assert request["gateway_id"] == stage.gateway_id
        assert request["host_node_id"] == stage.host_node_id
        assert request["attempt_id"] == handoff.attempt_id
        assert request["operation_id"] == handoff.operation_id
        assert request["workspace_id"] == handoff.workspace_id
        assert request["binding_revision_id"] == handoff.binding_revision_id
        assert request["policy_revision_id"] == handoff.policy_revision_id
        assert request["voice_revision_id"] is None
        assert request["deadline_at"] == "2026-12-02T12:00:00.123457Z"
        command_payload: dict[str, Any] = dict(command)
        assert (
            request["command_digest"]
            == "sha256:" + hashlib.sha256(rfc8785.dumps(command_payload)).hexdigest()
        )
        assert request["max_output_audio_ms"] is None
        assert request["sample_rate_hz"] is None
        assert effective_execution_request(request)["output_stream_id"] is None


def test_submit_supports_review_only_with_explicit_null_vocabulary() -> None:
    handoff = _handoff({**_ASR, "vocabulary_set_revision": None})
    [request] = build_realtime_submit_requests(replace(handoff, stages=handoff.stages[1:]))
    assert request["command"]["stage_role"] == "asr_review"


def test_submit_rejects_asr_outside_the_execution_contract() -> None:
    handoff = _handoff({**_ASR, "max_segment_ms": 0})
    with pytest.raises(SessionUnavailableError):
        build_realtime_submit_requests(handoff)


def test_submit_rejects_an_asr_snapshot_with_an_unapproved_private_field() -> None:
    handoff = _handoff({**_ASR, "temperature": 0.5})
    with pytest.raises(SessionUnavailableError):
        build_realtime_submit_requests(handoff)
