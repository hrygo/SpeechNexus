from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import Mock

import pytest
from speechnexus_contracts.execution_models import SubmitExecutionRequest

from speechnexus_backend.speech.domain.admission import AdmissionFact
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeConnectionAdmission,
    RealtimeSession,
    SessionPlan,
    SessionUnavailableError,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection
from speechnexus_backend.speech.infrastructure.realtime_operation_sql import project_operations
from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TtsCancellationFence,
)
from speechnexus_portable_sql.clock import to_epoch_us

_NOW = datetime(2026, 12, 3, tzinfo=UTC)
_DISPATCHED = _NOW + timedelta(seconds=1)
_REVIEW_RELEASED = _NOW + timedelta(seconds=3)
_PREVIEW_RELEASED = _NOW + timedelta(seconds=4)
_CLOSED = _NOW + timedelta(seconds=5)
_QUALIFICATION = "sha256:" + "0" * 64
_PREVIEW_EVIDENCE = "sha256:" + "1" * 64
_REVIEW_EVIDENCE = "sha256:" + "2" * 64
_ADMISSION = RealtimeConnectionAdmission("connection", 1, _NOW, Mock(spec=AdmissionFact))


def _session(*, duplex: bool = False, preview: bool = True) -> RealtimeSession:
    asr = {
        "task_kind": "asr_realtime",
        "stage_roles": ["asr_preview", "asr_review"] if preview else ["asr_review"],
        "qualification_report_digest": _QUALIFICATION,
        "input": {"sample_rate_hz": 16000},
    }
    tts = {"task_kind": "tts_realtime", "stage_roles": ["tts_talker"]}
    command = {"task_kind": "duplex_realtime", "components": {"asr": asr, "tts": tts}}
    plan = SessionPlan(
        {
            "profile": {"id": "profile", "revision": "1"},
            "models": {"asr": {"id": "model", "revision": "1"}},
            "parameters": {"asr": {"language": "zh", "max_segment_ms": 2000}},
        },
        {},
        command if duplex else asr,
    )
    return RealtimeSession("session", "deployment", "workspace", _NOW, _CLOSED, plan, "admitting")


def _submit(kind: str, role: str) -> SubmitExecutionRequest:
    command = {"kind": kind, "stage_role": role, "parameters": {"response_format": "json"}}
    # The producer already parses requests. This fixture keeps only fields read by the projection.
    return cast(
        SubmitExecutionRequest,
        {
            "operation_id": "operation",
            "attempt_id": "attempt",
            "stage_id": f"stage-{role}",
            "lease_id": f"lease-{role}",
            "submit_intent_id": f"submit-{role}",
            "command_digest": canonical_digest(command),
            "command": command,
        },
    )


_PREVIEW = _submit("asr", "asr_preview")
_REVIEW = _submit("asr", "asr_review")
_TTS = _submit("tts", "tts_talker")


def _row(submit: SubmitExecutionRequest, **overrides: Any) -> dict[str, Any]:
    return {
        "lease_state": "reserved",
        "cleanup_state": "pending",
        "budget_released_at_us": None,
        "quota_state": "held",
        "requested_at": None,
        "close_source": None,
        "s_submit_intent_id": submit["submit_intent_id"],
        "s_command_digest": submit["command_digest"],
        "s_execution_state": "submitting",
        "s_cleanup_state": "pending",
        "s_error_code": None,
        "s_dispatched_at_us": None,
        "s_terminated_at_us": None,
        "g_claimed_at_us": None,
        "n_recorded_at_us": None,
        "t_recorded_at_us": None,
        "v_no_dispatch_metadata_absent": 1,
        "e_evidence_kind": None,
        "e_evidence_digest": None,
        "e_observed_at_us": None,
        "e_execution_stopped": None,
        "e_resources_released": None,
        **overrides,
    }


def _dispatch() -> dict[str, Any]:
    return {
        "lease_state": "executing",
        "s_execution_state": "executing",
        "s_dispatched_at_us": to_epoch_us(_DISPATCHED),
        "g_claimed_at_us": to_epoch_us(_NOW),
        "n_recorded_at_us": to_epoch_us(_DISPATCHED),
        "n_stream_id": "connection",
        "n_stream_epoch": 1,
        "v_no_dispatch_metadata_absent": 0,
    }


def _success(at: datetime, evidence_digest: str) -> dict[str, Any]:
    stopped_at_us = to_epoch_us(_NOW + timedelta(seconds=2))
    return {
        **_dispatch(),
        "lease_state": "released",
        "cleanup_state": "complete",
        "budget_released_at_us": to_epoch_us(at),
        "s_execution_state": "succeeded",
        "s_cleanup_state": "complete",
        "s_terminated_at_us": stopped_at_us,
        "e_evidence_kind": "engine_terminal_response",
        "e_evidence_digest": evidence_digest,
        "e_observed_at_us": stopped_at_us,
        "e_execution_stopped": 1,
        "e_resources_released": 1,
    }


def _project(
    session: RealtimeSession,
    stages: tuple[tuple[SubmitExecutionRequest, dict[str, Any]], ...],
    fence: TtsCancellationFence | None = None,
) -> RealtimeSession:
    rows = {submit["lease_id"]: row for submit, row in stages}

    def execute(_query: str, parameters: tuple[str, ...]) -> Mock:
        return Mock(fetchone=Mock(return_value=rows[parameters[2]]))

    snapshot = cast(SpeechConnection, Mock(execute=execute))
    return project_operations(
        snapshot,
        session,
        tuple(submit for submit, _ in stages),
        _ADMISSION,
        tts_cancellation=fence,
    )


def test_preview_dispatch_activates_one_public_asr_operation_before_review() -> None:
    preview = _row(_PREVIEW, **_dispatch())
    stages = ((_REVIEW, _row(_REVIEW)), (_PREVIEW, preview))
    session = _project(_session(), stages)

    (operation,) = session.public_operations
    assert session.status == "active"
    assert (operation.operation_id, operation.status, operation.cleanup_state) == (
        "operation",
        "running",
        "pending",
    )
    assert operation.updated_at == _DISPATCHED and operation.receipt is None

    preview["n_stream_epoch"] = 2
    with pytest.raises(SessionUnavailableError):
        _project(_session(), stages)


def test_duplex_asr_waits_for_preview_release_and_preserves_tts_cancellation() -> None:
    preview = _row(_PREVIEW, **{**_dispatch(), "lease_state": "quarantined"})
    review = _row(_REVIEW, **_success(_REVIEW_RELEASED, _REVIEW_EVIDENCE))
    tts = _row(
        _TTS,
        lease_state="released",
        cleanup_state="complete",
        budget_released_at_us=to_epoch_us(_REVIEW_RELEASED),
        s_execution_state="failed",
        s_cleanup_state="not_required",
        s_error_code="gateway_barrier_fenced",
    )
    fence = TtsCancellationFence(_TTS["lease_id"], _DISPATCHED)
    stages = ((_PREVIEW, preview), (_REVIEW, review), (_TTS, tts))

    asr, tts_operation = _project(_session(duplex=True), stages, fence).public_operations
    assert (asr.operation_id, asr.status, asr.cleanup_state) == (
        "operation-asr",
        "running",
        "quarantined",
    )
    assert asr.receipt is None
    assert (tts_operation.operation_id, tts_operation.status, tts_operation.cleanup_state) == (
        "operation-tts",
        "cancelled",
        "complete",
    )

    preview.update(_success(_PREVIEW_RELEASED, _PREVIEW_EVIDENCE))
    asr, cancelled = _project(_session(duplex=True), stages, fence).public_operations
    assert (asr.status, asr.cleanup_state, asr.updated_at) == (
        "succeeded",
        "complete",
        _PREVIEW_RELEASED,
    )
    receipt_digest = canonical_digest(
        ["realtime-asr-receipt", "operation", "attempt", _QUALIFICATION, _REVIEW_EVIDENCE]
    )
    assert asr.receipt is not None
    assert asr.receipt["receipt_id"] == "receipt-" + receipt_digest.removeprefix("sha256:")
    assert cancelled == tts_operation

    preview["e_resources_released"] = 0
    with pytest.raises(SessionUnavailableError):
        _project(_session(duplex=True), stages, fence)


def test_preview_success_with_no_review_dispatch_cannot_complete_asr_successfully() -> None:
    session = replace(_session(), status="closed", cleanup_complete=True, closed_at=_CLOSED)
    preview = _row(
        _PREVIEW, **_success(_PREVIEW_RELEASED, _PREVIEW_EVIDENCE), quota_state="released"
    )
    review = _row(
        _REVIEW,
        lease_state="released",
        cleanup_state="complete",
        budget_released_at_us=to_epoch_us(_REVIEW_RELEASED),
        quota_state="released",
        s_execution_state="failed",
        s_cleanup_state="not_required",
        s_error_code="gateway_barrier_fenced",
        close_source="cancel",
    )
    (operation,) = _project(session, ((_PREVIEW, preview), (_REVIEW, review))).public_operations
    assert (operation.status, operation.cleanup_state, operation.updated_at) == (
        "cancelled",
        "complete",
        _CLOSED,
    )
    assert operation.receipt is None


def test_duplex_partial_asr_release_with_no_session_closure_stays_readable() -> None:
    review = _row(
        _REVIEW,
        lease_state="released",
        cleanup_state="complete",
        budget_released_at_us=to_epoch_us(_REVIEW_RELEASED),
        s_submit_intent_id=None,
        s_command_digest=None,
        s_execution_state=None,
        s_cleanup_state=None,
        v_no_dispatch_metadata_absent=None,
    )
    session = _project(
        _session(duplex=True), ((_PREVIEW, _row(_PREVIEW)), (_REVIEW, review), (_TTS, _row(_TTS)))
    )
    assert session.status == "admitting"
    assert [(op.status, op.cleanup_state) for op in session.public_operations] == [
        ("accepted", "pending"),
        ("accepted", "pending"),
    ]


@pytest.mark.parametrize(
    "submits",
    [(_REVIEW,), (_PREVIEW, _PREVIEW), (_PREVIEW, _REVIEW, _REVIEW)],
    ids=["missing-preview", "missing-review", "duplicate-review"],
)
def test_operation_projection_requires_one_submit_per_original_asr_role(
    submits: tuple[SubmitExecutionRequest, ...],
) -> None:
    with pytest.raises(SessionUnavailableError):
        _project(_session(), tuple((submit, _row(submit)) for submit in submits))


def test_review_only_plan_preserves_existing_public_operation() -> None:
    session = _project(_session(preview=False), ((_REVIEW, _row(_REVIEW, **_dispatch())),))
    (operation,) = session.public_operations
    assert (session.status, operation.operation_id, operation.status, operation.cleanup_state) == (
        "active",
        "operation",
        "running",
        "pending",
    )
