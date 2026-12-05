"""Read and advance realtime session cleanup under the parent's row lock."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal

from speechnexus_backend.speech.domain.lease_release import (
    ReleaseLease,
    release_already_recorded,
    require_complete_stages,
)
from speechnexus_backend.speech.domain.leases import LeaseRejectedError
from speechnexus_backend.speech.domain.owners import REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeAbortTarget,
    RealtimeSession,
    SessionUnavailableError,
)
from speechnexus_backend.speech.domain.tts_settlement import AbortReason
from speechnexus_backend.speech.infrastructure.leases_sql import _record
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection
from speechnexus_portable_sql.clock import to_epoch_us
from speechnexus_portable_sql.realtime_fence import LOCK_ADMISSION_ATTEMPT

type CloseSource = Literal["cancel", "disconnect", "deadline"]
type Row = dict[str, Any]

_CLOSURE_COLUMNS = "close_mode, requested_at, settled_at"

_ABORT_REASONS: dict[CloseSource, AbortReason] = {
    "cancel": "client_cancelled",
    "deadline": "deadline_exceeded",
    "disconnect": "stream_disconnected",
}


def find_closure(connection: SpeechConnection, session: RealtimeSession) -> Row | None:
    return connection.execute(
        "SELECT " + _CLOSURE_COLUMNS + " FROM speech_realtime_session_closures "
        "WHERE deployment_id = ? AND session_id = ?",
        (session.deployment_id, session.session_id),
    ).fetchone()


def project_closure(session: RealtimeSession, close: Mapping[str, Any] | None) -> RealtimeSession:
    if session.closed_at is not None:
        raise SessionUnavailableError
    if close is None:
        return replace(session, status="admitting")
    mode = close["close_mode"]
    if mode not in ("abort", "drain"):
        raise SessionUnavailableError
    if close["settled_at"] is not None:
        return replace(
            session,
            status="closed",
            closed_at=close["settled_at"],
            cleanup_complete=True,
            close_mode=mode,
        )
    return replace(session, status="draining", close_mode=mode)


def request_closure(
    connection: SpeechConnection,
    session: RealtimeSession,
    existing: Row | None,
    *,
    pin: Row,
    mode: CancelMode,
    source: CloseSource,
    now: datetime,
) -> Row:
    if existing is not None and (
        existing["settled_at"] is not None or existing["close_mode"] != "drain" or mode != "abort"
    ):
        return existing
    # The gateway takes this same attempt lock before adjudicating new submits.
    # Closing holds the session lock, then the attempt, and enters no resource locks.
    locked = connection.execute(
        LOCK_ADMISSION_ATTEMPT, (pin["operation_id"], pin["attempt_id"])
    ).fetchone()
    if locked is None:
        raise SessionUnavailableError
    if existing is None:
        updated = connection.execute(
            "INSERT INTO speech_realtime_session_closures "
            "(deployment_id, session_id, close_mode, close_source, requested_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (session.deployment_id, session.session_id, mode, source, now),
        )
    else:
        updated = connection.execute(
            "UPDATE speech_realtime_session_closures SET close_mode = 'abort', close_source = ? "
            "WHERE deployment_id = ? AND session_id = ? AND settled_at IS NULL "
            "AND close_mode = 'drain'",
            (source, session.deployment_id, session.session_id),
        )
    if updated.rowcount != 1:
        raise SessionUnavailableError
    row = find_closure(connection, session)
    if row is None:
        raise SessionUnavailableError
    return row


def mark_settled(
    connection: SpeechConnection, session: RealtimeSession, now: datetime
) -> RealtimeSession:
    updated = connection.execute(
        "UPDATE speech_realtime_session_closures SET settled_at = ? "
        "WHERE deployment_id = ? AND session_id = ? AND settled_at IS NULL",
        (now, session.deployment_id, session.session_id),
    )
    if updated.rowcount != 1:
        raise SessionUnavailableError
    row = find_closure(connection, session)
    if row is None:
        raise SessionUnavailableError
    return project_closure(session, row)


@dataclass(frozen=True, slots=True)
class ClosureLeases:
    deadline_at_us: int
    pending: tuple[ReleaseLease, ...]


def read_closure_leases(
    connection: SpeechConnection,
    session: RealtimeSession,
    pin: Row,
    *,
    clock: Callable[[], datetime],
    cancelled_tts_lease_id: str | None = None,
) -> ClosureLeases:
    # A single statement observes both lease rows and attempt quota consistently
    # while a separate release transaction may settle its last stage.
    rows = connection.execute(
        "SELECT l.*, a.required_stage_ids, a.quota_state, a.workspace_id, a.request_digest "
        "FROM admission_attempts AS a JOIN admission_leases AS l "
        "ON l.operation_id = a.operation_id AND l.attempt_id = a.attempt_id "
        "WHERE a.operation_id = ? AND a.attempt_id = ? ORDER BY l.lease_id",
        (pin["operation_id"], pin["attempt_id"]),
    ).fetchmany(65)
    if not 1 <= len(rows) <= 64:
        raise SessionUnavailableError
    first = rows[0]
    deadline = first["deadline_at_us"]
    if (
        first["workspace_id"] != session.workspace_id
        or first["request_digest"] != pin["admission_request_digest"]
        or any(row["deadline_at_us"] != deadline for row in rows)
    ):
        raise SessionUnavailableError
    try:
        _require_original_stages(rows)
        _require_tts_lease(rows, cancelled_tts_lease_id)
        observed_at_us = to_epoch_us(clock())
        pending = []
        for row in rows:
            lease = _record(row)
            request = ReleaseLease(lease.lease_id, lease.version)
            if not release_already_recorded(lease, request, observed_at_us):
                pending.append(request)
    except LeaseRejectedError, KeyError, TypeError, ValueError, RecursionError:
        raise SessionUnavailableError from None
    if bool(pending) == (first["quota_state"] == "released"):
        raise SessionUnavailableError
    return ClosureLeases(deadline, tuple(pending))


def _require_original_stages(rows: list[Row]) -> None:
    stages = json.loads(rows[0]["required_stage_ids"])
    if not isinstance(stages, list):
        raise ValueError
    require_complete_stages(tuple(stages), tuple(row["stage_id"] for row in rows))


def _require_tts_lease(rows: list[Row], lease_id: str | None) -> None:
    if lease_id is not None and [
        row["lease_id"] for row in rows if row["pool_id"] == REALTIME_TTS_POOL
    ] != [lease_id]:
        raise SessionUnavailableError


def read_abort_targets(
    connection: SpeechConnection,
    deployment_id: str,
    session_id: str,
    *,
    gateway_id: str,
    host_node_id: str,
) -> tuple[RealtimeAbortTarget, ...]:
    # Validate the exact stage set from the pinned attempt in one snapshot.
    # Gateway and host scope only the live submits, so stages elsewhere still
    # participate in that check.
    rows = connection.execute(
        "SELECT c.close_source, p.operation_id, p.attempt_id, a.required_stage_ids, "
        "l.lease_id, l.stage_id, l.pool_id, l.fencing_token, s.submit_intent_id, "
        "t.lease_id AS cancelled_tts_lease_id "
        "FROM speech_realtime_session_connections AS p "
        "LEFT JOIN speech_realtime_session_closures AS c "
        "ON c.deployment_id = p.deployment_id AND c.session_id = p.session_id "
        "JOIN speech_realtime_sessions AS r "
        "ON r.deployment_id = p.deployment_id AND r.session_id = p.session_id "
        "LEFT JOIN speech_realtime_tts_cancellations AS t "
        "ON t.deployment_id = p.deployment_id AND t.session_id = p.session_id "
        "AND t.workspace_id = r.workspace_id "
        "LEFT JOIN admission_attempts AS a "
        "ON a.operation_id = p.operation_id AND a.attempt_id = p.attempt_id "
        "AND a.workspace_id = r.workspace_id AND a.request_digest = p.admission_request_digest "
        "AND a.service_class = 'realtime' AND r.closed_at IS NULL "
        "LEFT JOIN admission_leases AS l "
        "ON l.operation_id = a.operation_id AND l.attempt_id = a.attempt_id "
        "LEFT JOIN submit_intents AS s "
        "ON s.lease_id = l.lease_id AND s.operation_id = l.operation_id "
        "AND s.attempt_id = l.attempt_id "
        "AND l.gateway_id = ? AND l.host_node_id = ? "
        "AND (c.close_mode = 'abort' OR s.lease_id = t.lease_id) "
        "AND l.lease_state IN ('reserved', 'executing', 'stopping', 'quarantined') "
        "AND l.budget_released_at_us IS NULL "
        "AND ((s.execution_state IN ('submitting', 'executing', 'stopping') "
        "AND s.cleanup_state = 'pending') "
        "OR (s.execution_state = 'unknown_quarantined' AND s.cleanup_state = 'quarantined')) "
        "WHERE p.deployment_id = ? AND p.session_id = ? AND c.settled_at IS NULL "
        "AND (c.close_mode = 'abort' OR t.lease_id IS NOT NULL) ORDER BY l.lease_id",
        (gateway_id, host_node_id, deployment_id, session_id),
    ).fetchmany(65)
    if not rows:
        return ()
    if len(rows) > 64:
        raise SessionUnavailableError
    try:
        _require_original_stages(rows)
        cancelled_tts_lease_id = rows[0]["cancelled_tts_lease_id"]
        _require_tts_lease(rows, cancelled_tts_lease_id)
        return tuple(
            RealtimeAbortTarget(
                submit_intent_id=row["submit_intent_id"],
                operation_id=row["operation_id"],
                attempt_id=row["attempt_id"],
                pool_id=row["pool_id"],
                fencing_token=row["fencing_token"],
                reason=_ABORT_REASONS[
                    "cancel" if row["lease_id"] == cancelled_tts_lease_id else row["close_source"]
                ],
            )
            for row in rows
            if row["submit_intent_id"] is not None
        )
    except LeaseRejectedError, KeyError, TypeError, ValueError, RecursionError:
        raise SessionUnavailableError from None


def closure_candidates(
    connection: SpeechConnection,
    deployment_id: str,
    *,
    after_session_id: str,
    now_us: int,
    limit: int,
) -> tuple[str, ...]:
    rows = connection.execute(
        "SELECT p.session_id FROM speech_realtime_session_connections AS p "
        "LEFT JOIN speech_realtime_session_closures AS c "
        "ON c.deployment_id = p.deployment_id AND c.session_id = p.session_id "
        "WHERE p.deployment_id = ? AND p.session_id > ? AND c.settled_at IS NULL "
        "AND (c.session_id IS NOT NULL OR EXISTS (SELECT 1 FROM admission_leases AS l "
        "WHERE l.operation_id = p.operation_id AND l.attempt_id = p.attempt_id "
        "AND l.deadline_at_us <= ?) OR EXISTS ("
        "SELECT 1 FROM speech_realtime_tts_cancellations AS t "
        "JOIN admission_leases AS l ON l.lease_id = t.lease_id "
        "WHERE t.deployment_id = p.deployment_id AND t.session_id = p.session_id "
        "AND (l.lease_state <> 'released' OR l.cleanup_state <> 'complete' "
        "OR l.budget_released_at_us IS NULL))) ORDER BY p.session_id",
        (deployment_id, after_session_id, now_us),
    ).fetchmany(limit)
    return tuple(row["session_id"] for row in rows)
