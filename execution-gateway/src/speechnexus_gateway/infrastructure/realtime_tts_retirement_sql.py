"""Retain positive native retirement observations against exact original permits."""

from collections.abc import Callable
from datetime import datetime
from typing import cast

from speechnexus_gateway.application.realtime_tts_units import (
    RealtimeTtsRetirementCandidate,
    realtime_tts_unit_request_id,
)
from speechnexus_gateway.application.recover_executions import MAX_SWEEP_LIMIT
from speechnexus_gateway.domain.realtime_stream import TTS_REALTIME_POOL_ID, RealtimeStreamIdentity
from speechnexus_gateway.domain.submission import (
    MAX_ORIGINAL_COMMAND_BYTES,
    CleanupState,
    StaleSubmissionVersionError,
    SubmissionStoreError,
)
from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget
from speechnexus_gateway.infrastructure.cancellation_fence_sql import read_realtime_submit_pin
from speechnexus_gateway.infrastructure.original_command_sql import read_original_request
from speechnexus_gateway.infrastructure.realtime_asr_close_sql import RealtimeAsrCloseCursor
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    _lock_authority_rows,
    lock_submit_intent,
    read_submit_intent,
    to_unix_micros,
)
from speechnexus_portable_sql.lease_binding import JOIN_LEASE_INSTANCE

_SELECT_UNIT_FIELDS = (
    "SELECT u.submit_intent_id, u.text_seq, u.stream_id, u.stream_epoch, u.request_id, "
    "u.recorded_at_us FROM gateway_realtime_tts_units AS u "
)
_SELECT_CANDIDATES = (
    _SELECT_UNIT_FIELDS + "JOIN submit_intents AS s ON s.submit_intent_id = u.submit_intent_id "
    "JOIN admission_leases AS l ON l.lease_id = s.lease_id "
    "AND l.operation_id = s.operation_id AND l.attempt_id = s.attempt_id "
    + JOIN_LEASE_INSTANCE
    + " LEFT JOIN gateway_realtime_tts_unit_retirements AS r "
    "ON r.submit_intent_id = u.submit_intent_id AND r.text_seq = u.text_seq "
    "WHERE l.host_node_id = ? AND l.gateway_id = ? AND l.pool_id = ? "
    "AND l.instance_id = ? AND l.instance_generation = ? AND engine.binding_revision_id = ? "
    "AND l.budget_released_at_us IS NULL AND s.cleanup_state = 'pending' "
    "AND r.submit_intent_id IS NULL "
    "AND (u.submit_intent_id > ? OR (u.submit_intent_id = ? AND u.text_seq > ?)) "
    "ORDER BY u.submit_intent_id, u.text_seq"
)
_SELECT_PERMIT = _SELECT_UNIT_FIELDS + "WHERE u.submit_intent_id = ? AND u.text_seq = ?"
_SELECT_RECORDED = (
    "SELECT observed_at_us FROM gateway_realtime_tts_unit_retirements "
    "WHERE submit_intent_id = ? AND text_seq = ?"
)
_INSERT_RETIREMENT = (
    "INSERT INTO gateway_realtime_tts_unit_retirements "
    "(submit_intent_id, text_seq, observed_at_us) "
    "VALUES (?, ?, ?)"
)


def list_realtime_tts_retirement_candidates_in_transaction(
    cursor: SubmitCursor,
    target: RealtimeTtsExecutionTarget,
    *,
    limit: int,
    after: tuple[str, int] | None,
) -> tuple[RealtimeTtsRetirementCandidate, ...]:
    """Discover a page of unresolved original permits on the configured generation."""
    if type(limit) is not int or not 1 <= limit <= MAX_SWEEP_LIMIT:
        raise ValueError("realtime TTS retirement requires a bounded page")
    after_submit, after_seq = after or ("", -1)
    cursor.execute(
        _SELECT_CANDIDATES,
        (
            target.host_node_id,
            target.gateway_id,
            target.pool_id,
            target.instance_id,
            target.instance_generation,
            target.binding_revision_id,
            after_submit,
            after_submit,
            after_seq,
        ),
    )
    rows = cast(RealtimeAsrCloseCursor, cursor).fetchmany(limit)
    return tuple(RealtimeTtsRetirementCandidate(**row) for row in rows)


def record_realtime_tts_retirement_in_transaction(
    cursor: SubmitCursor,
    candidate: RealtimeTtsRetirementCandidate,
    target: RealtimeTtsExecutionTarget,
    *,
    clock: Callable[[], datetime],
) -> None:
    """Recheck the same generation and permit under the original submit lock."""
    hint = read_submit_intent(cursor, candidate.submit_intent_id)
    if (
        hint is None
        or hint.identity.pool_id != TTS_REALTIME_POOL_ID
        or RealtimeTtsExecutionTarget.from_admission(hint.identity) != target
    ):
        raise StaleSubmissionVersionError("retirement does not cover the original TTS owner")
    identity = hint.identity
    _lock_authority_rows(cursor, identity)
    current = lock_submit_intent(cursor, candidate.submit_intent_id)
    if current.identity != identity or current.request_digest != hint.request_digest:
        raise StaleSubmissionVersionError("the original realtime TTS submit changed")
    if current.execution_state.is_terminal or current.cleanup_state is not CleanupState.PENDING:
        return

    request = read_original_request(cursor, current, max_document_bytes=MAX_ORIGINAL_COMMAND_BYTES)
    pin = read_realtime_submit_pin(
        cursor,
        identity,
        request.request_document,
        expected_stream=(candidate.stream_id, candidate.stream_epoch),
    )
    opening = RealtimeStreamIdentity(
        candidate.submit_intent_id,
        identity.operation_id,
        identity.attempt_id,
        pin.stream_id,
        pin.stream_epoch,
        identity.fencing_token,
    )
    cursor.execute(_SELECT_PERMIT, candidate.key)
    rows = cursor.fetchall()
    at_us = to_unix_micros(clock())
    if (
        len(rows) != 1
        or RealtimeTtsRetirementCandidate(**rows[0]) != candidate
        or candidate.request_id != realtime_tts_unit_request_id(opening, candidate.text_seq)
        or current.dispatched_at is None
        or not to_unix_micros(current.dispatched_at) <= candidate.recorded_at_us <= at_us
    ):
        raise SubmissionStoreError("retirement does not name the original TTS send permit")

    cursor.execute(_SELECT_RECORDED, candidate.key)
    previous = cursor.fetchall()
    if previous:
        observed = previous[0]["observed_at_us"]
        if type(observed) is not int or not candidate.recorded_at_us <= observed <= at_us:
            raise SubmissionStoreError("the original TTS retirement time is unverifiable")
        return
    cursor.execute(_INSERT_RETIREMENT, (*candidate.key, at_us))
