"""Project public realtime operations from their original execution and release evidence."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from speechnexus_contracts.execution_models import SubmitExecutionRequest

from speechnexus_backend.speech.domain.job_dispatch import VERIFIED_STOP_EVIDENCE_KINDS
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_OPERATION_KINDS,
    RealtimeConnectionAdmission,
    RealtimeOperation,
    RealtimeOperationKind,
    RealtimeOperationStatus,
    RealtimeSession,
    SessionUnavailableError,
    realtime_public_operation_id,
)
from speechnexus_backend.speech.domain.runtime_intents import digest
from speechnexus_backend.speech.infrastructure.execution_release_schema import RELEASE_GUARD_VIEW
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    realtime_component_plan,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TtsCancellationFence,
)
from speechnexus_portable_sql.clock import to_epoch_us

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ABORT_ERRORS = {"deadline": "deadline_exceeded", "disconnect": "stream_disconnected"}

type _ReleasedExecution = Literal["succeeded", "failed", "aborted"]

# The query and its role replay share one declaration for each private relation.
_OPERATION_COLUMNS = {
    "s": (
        "submit_intents",
        (
            "submit_intent_id",
            "lease_id",
            "command_digest",
            "execution_state",
            "cleanup_state",
            "error_code",
            "dispatched_at_us",
            "terminated_at_us",
        ),
    ),
    "g": ("gateway_realtime_stream_claims", ("submit_intent_id", "claimed_at_us")),
    "n": (
        "gateway_realtime_asr_segments",
        ("submit_intent_id", "segment_seq", "stream_id", "stream_epoch", "recorded_at_us"),
    ),
    "t": (
        "gateway_realtime_tts_units",
        ("submit_intent_id", "start_sample", "stream_id", "stream_epoch", "recorded_at_us"),
    ),
    "v": (RELEASE_GUARD_VIEW, ("submit_intent_id", "no_dispatch_metadata_absent")),
    "e": (
        "execution_stop_evidence",
        (
            "submit_intent_id",
            "evidence_kind",
            "evidence_digest",
            "observed_at_us",
            "execution_stopped",
            "resources_released",
        ),
    ),
}
OPERATION_READ_COLUMNS = {
    relation: frozenset(columns) for relation, columns in _OPERATION_COLUMNS.values()
}
_OPERATION_SELECT = ", ".join(
    f"{alias}.{column} AS {alias}_{column}"
    for alias, (_, columns) in _OPERATION_COLUMNS.items()
    for column in columns
)


def project_operations(
    connection: SpeechConnection,
    session: RealtimeSession,
    submits: tuple[SubmitExecutionRequest, ...],
    admission: RealtimeConnectionAdmission,
    *,
    tts_cancellation: TtsCancellationFence | None,
) -> RealtimeSession:
    """Use the caller's snapshot for public operations and session status."""
    duplex = session.plan.supports_public_duplex
    if duplex:
        expected = REALTIME_DUPLEX_OPERATION_KINDS
    elif session.plan.supports_public_review:
        expected = ("asr",)
    else:
        expected = ("tts",)
    primary_roles: dict[RealtimeOperationKind, tuple[str, str]] = {
        kind: (kind, "asr_review" if kind == "asr" else "tts_talker") for kind in expected
    }
    expected_roles = set(primary_roles.values())
    preview_role = ("asr", "asr_preview")
    if session.plan.has_public_asr_preview:
        expected_roles.add(preview_role)
    by_role: dict[tuple[str, str], SubmitExecutionRequest] = {
        (submit["command"]["kind"], submit["command"]["stage_role"]): submit for submit in submits
    }
    if len(submits) != len(expected_roles) or by_role.keys() != expected_roles:
        raise SessionUnavailableError
    if tts_cancellation is not None and (
        not duplex or tts_cancellation.lease_id != by_role[primary_roles["tts"]]["lease_id"]
    ):
        raise SessionUnavailableError

    projections = tuple(
        _project_operation(
            connection,
            session,
            by_role[primary_roles[kind]],
            admission,
            kind,
            duplex=duplex,
            preview=by_role.get(preview_role) if kind == "asr" else None,
            cancellation_requested_at=(
                tts_cancellation.requested_at
                if kind == "tts" and tts_cancellation is not None
                else None
            ),
        )
        for kind in expected
    )
    operations = tuple(operation for operation, _ in projections)
    status = session.status
    if session.cleanup_complete and any(op.status == "failed" for op in operations):
        status = "failed"
    elif status == "admitting" and any(
        active or (duplex and op.status != "accepted") for op, active in projections
    ):
        status = "active"
    return replace(
        session,
        status=status,
        operation=None if duplex else operations[0],
        operations=operations if duplex else (),
    )


def _read_stage(
    connection: SpeechConnection,
    session: RealtimeSession,
    submit: SubmitExecutionRequest,
    admission: RealtimeConnectionAdmission,
    dispatch: Literal["n", "t"],
) -> dict[str, Any]:
    row = connection.execute(
        "SELECT l.lease_state, l.cleanup_state, l.budget_released_at_us, a.quota_state, "
        "c.close_source, c.requested_at, " + _OPERATION_SELECT + " "
        "FROM admission_leases AS l "
        "JOIN admission_attempts AS a "
        "ON a.operation_id = l.operation_id AND a.attempt_id = l.attempt_id "
        "LEFT JOIN speech_realtime_session_closures AS c "
        "ON c.deployment_id = ? AND c.session_id = ? "
        "LEFT JOIN submit_intents AS s ON s.lease_id = l.lease_id "
        "LEFT JOIN gateway_realtime_stream_claims AS g ON g.submit_intent_id = s.submit_intent_id "
        "LEFT JOIN gateway_realtime_asr_segments AS n "
        "ON n.submit_intent_id = s.submit_intent_id AND n.segment_seq = 0 "
        "LEFT JOIN gateway_realtime_tts_units AS t "
        "ON t.submit_intent_id = s.submit_intent_id AND t.start_sample = 0 "
        f"LEFT JOIN {RELEASE_GUARD_VIEW} AS v ON v.submit_intent_id = s.submit_intent_id "
        "LEFT JOIN execution_stop_evidence AS e ON e.submit_intent_id = s.submit_intent_id "
        "WHERE l.lease_id = ? AND l.operation_id = ? AND l.attempt_id = ? AND l.stage_id = ?",
        (
            session.deployment_id,
            session.session_id,
            submit["lease_id"],
            submit["operation_id"],
            submit["attempt_id"],
            submit["stage_id"],
        ),
    ).fetchone()
    if row is None or (
        row["s_submit_intent_id"] is not None
        and (row["s_submit_intent_id"], row["s_command_digest"])
        != (submit["submit_intent_id"], submit["command_digest"])
    ):
        raise SessionUnavailableError

    dispatch_intent = row[f"{dispatch}_recorded_at_us"]
    claimed = row["g_claimed_at_us"]
    state = row["s_execution_state"]
    if dispatch_intent is not None:
        if (
            (row[f"{dispatch}_stream_id"], row[f"{dispatch}_stream_epoch"])
            != (admission.connection_id, admission.stream_epoch)
            or dispatch_intent != row["s_dispatched_at_us"]
            or claimed is None
            or not 0 < claimed <= dispatch_intent
        ):
            raise SessionUnavailableError
    elif state in ("executing", "succeeded"):
        raise SessionUnavailableError
    return row


def _project_operation(
    connection: SpeechConnection,
    session: RealtimeSession,
    submit: SubmitExecutionRequest,
    admission: RealtimeConnectionAdmission,
    kind: RealtimeOperationKind,
    *,
    duplex: bool,
    preview: SubmitExecutionRequest | None,
    cancellation_requested_at: datetime | None,
) -> tuple[RealtimeOperation, bool]:
    dispatch: Literal["n", "t"] = "n" if kind == "asr" else "t"
    # ASR review determines the outcome. Preview contributes progress and release evidence.
    primary = _read_stage(connection, session, submit, admission, dispatch)
    rows: tuple[dict[str, Any], ...] = (primary,)
    if preview is not None:
        rows += (_read_stage(connection, session, preview, admission, dispatch),)
    operation_id = realtime_public_operation_id(session.plan, submit["operation_id"], kind)
    admitted_at = admission.admitted_at
    released = tuple(
        _released_execution(row) if row["lease_state"] == "released" else None for row in rows
    )
    all_released = all(outcome is not None for outcome in released)
    if session.cleanup_complete and (
        session.closed_at is None
        or not all_released
        or any(
            row["quota_state"] != "released"
            or row["budget_released_at_us"] > to_epoch_us(session.closed_at)
            for row in rows
        )
    ):
        raise SessionUnavailableError
    if session.cleanup_complete or (duplex and all_released):
        settled_at = (
            _EPOCH + timedelta(microseconds=max(row["budget_released_at_us"] for row in rows))
            if duplex
            else session.closed_at
        )
        primary_outcome = released[0]
        if settled_at is None or primary_outcome is None:
            raise SessionUnavailableError
        return (
            _terminal(
                session,
                submit,
                operation_id,
                admitted_at,
                settled_at,
                primary,
                primary_outcome,
                kind,
                cancellation_requested_at,
            ),
            False,
        )

    updates = [admitted_at]
    for row in rows:
        for stamp in (row["g_claimed_at_us"], row[f"{dispatch}_recorded_at_us"]):
            if stamp is not None:
                updates.append(_EPOCH + timedelta(microseconds=stamp))
    if primary["requested_at"] is not None:
        updates.append(primary["requested_at"])
    if cancellation_requested_at is not None:
        updates.append(cancellation_requested_at)
    dispatched = any(row[f"{dispatch}_recorded_at_us"] is not None for row in rows)
    quarantined = any(
        row["lease_state"] == "quarantined" or row["s_cleanup_state"] == "quarantined"
        for row in rows
    )
    operation = RealtimeOperation(
        operation_id=operation_id,
        session_id=session.session_id,
        status="running" if dispatched else "accepted",
        cleanup_state="quarantined" if quarantined else "pending",
        created_at=admitted_at,
        updated_at=max(updates),
        kind=kind,
        cancellation_requested_at=cancellation_requested_at,
    )
    active = any(
        row["s_execution_state"] == "executing"
        and row["s_cleanup_state"] == "pending"
        and row["lease_state"] in ("reserved", "executing")
        for row in rows
    )
    return operation, active


def _released_execution(row: dict[str, Any]) -> _ReleasedExecution:
    """Check the original stage's release proof before interpreting public closure."""
    released_at_us = row["budget_released_at_us"]
    if row["cleanup_state"] != "complete" or released_at_us is None:
        raise SessionUnavailableError

    state = row["s_execution_state"]
    cleanup = row["s_cleanup_state"]
    evidence_kind = row["e_evidence_kind"]
    observed_at_us = row["e_observed_at_us"]
    stopped = (
        cleanup == "complete"
        and evidence_kind in VERIFIED_STOP_EVIDENCE_KINDS
        and row["e_execution_stopped"] == row["e_resources_released"] == 1
        and observed_at_us is not None
        and observed_at_us == row["s_terminated_at_us"]
        and observed_at_us <= released_at_us
    )
    undispatched = row["s_submit_intent_id"] is None or (
        state == "failed"
        and cleanup == "not_required"
        and row["v_no_dispatch_metadata_absent"] == 1
        and evidence_kind is None
    )
    if state == "succeeded" and stopped and evidence_kind == "engine_terminal_response":
        dispatched = row["s_dispatched_at_us"]
        if dispatched is None or observed_at_us < dispatched or row["s_error_code"] is not None:
            raise SessionUnavailableError
        try:
            digest(row["e_evidence_digest"])
        except TypeError, ValueError:
            raise SessionUnavailableError from None
        return "succeeded"
    if state == "failed" and (
        stopped or (undispatched and row["s_error_code"] not in (None, "gateway_barrier_fenced"))
    ):
        return "failed"
    if (state == "aborted" and stopped) or (
        undispatched
        and (row["s_submit_intent_id"] is None or row["s_error_code"] == "gateway_barrier_fenced")
    ):
        return "aborted"
    raise SessionUnavailableError


def _terminal(
    session: RealtimeSession,
    submit: SubmitExecutionRequest,
    operation_id: str,
    admitted_at: datetime,
    settled_at: datetime,
    row: dict[str, Any],
    outcome: _ReleasedExecution,
    kind: RealtimeOperationKind,
    cancellation_requested_at: datetime | None,
) -> RealtimeOperation:
    if admitted_at > settled_at or (
        cancellation_requested_at is not None and cancellation_requested_at > settled_at
    ):
        raise SessionUnavailableError
    receipt = None
    error_code = None
    status: RealtimeOperationStatus
    if outcome == "succeeded":
        status = "succeeded"
        receipt = _receipt(session, submit, row["e_evidence_digest"])
    elif outcome == "failed":
        status = "failed"
        error_code = "realtime_execution_failed"
    else:
        source = "cancel" if cancellation_requested_at is not None else row["close_source"]
        if source == "cancel":
            status = "cancelled"
        elif source in _ABORT_ERRORS:
            status = "failed"
            error_code = _ABORT_ERRORS[source]
        else:
            raise SessionUnavailableError
    return RealtimeOperation(
        operation_id=operation_id,
        session_id=session.session_id,
        status=status,
        cleanup_state="complete",
        created_at=admitted_at,
        updated_at=settled_at,
        receipt=receipt,
        error_code=error_code,
        kind=kind,
        cancellation_requested_at=cancellation_requested_at,
    )


def _receipt(
    session: RealtimeSession, submit: SubmitExecutionRequest, evidence_digest: str
) -> dict[str, Any]:
    effective_configuration = session.plan.effective_configuration
    submitted_command = submit["command"]
    if submitted_command["kind"] not in ("asr", "tts"):
        raise SessionUnavailableError
    kind = submitted_command["kind"]
    try:
        command = realtime_component_plan(session.plan, kind).command
        qualification_digest = command["qualification_report_digest"]
        digest(qualification_digest)
        parameters = effective_configuration["parameters"][kind]
        binding = effective_configuration["models"][kind]
        identity = canonical_digest(
            [
                f"realtime-{kind}-receipt",
                submit["operation_id"],
                submit["attempt_id"],
                qualification_digest,
                evidence_digest,
            ]
        )
        effective = {
            "profile": effective_configuration["profile"],
            "model_binding": {"id": binding["id"], "revision": binding["revision"]},
            "language": parameters["language"],
            "response_format": submitted_command["parameters"]["response_format"],
        }
        if kind == "asr":
            effective.update(
                max_segment_ms=parameters["max_segment_ms"],
                sample_rate_hz=command["input"]["sample_rate_hz"],
            )
        else:
            effective.update(
                voice=effective_configuration["voice"],
                sample_rate_hz=command["output"]["sample_rate_hz"],
            )
    except KeyError, TypeError, ValueError:
        raise SessionUnavailableError from None
    return {
        "receipt_id": "receipt-" + identity.removeprefix("sha256:"),
        "requested": {},
        "effective": effective,
        "observed": {},
        "missing": [],
        "unknown": ["observed.language", "observed.sample_rate_hz"],
    }
