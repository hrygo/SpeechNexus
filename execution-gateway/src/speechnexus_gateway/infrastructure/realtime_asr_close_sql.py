"""Resolve durably closed realtime stages using the original native request history."""

import hashlib
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from speechnexus_gateway.application.realtime_asr_segments import (
    realtime_asr_engine_request_id,
    realtime_asr_request_id,
)
from speechnexus_gateway.domain.canonical import DIGEST_PREFIX, canonical_json
from speechnexus_gateway.domain.realtime_stream import ASR_REALTIME_POOL_ID
from speechnexus_gateway.domain.recovery import engine_terminal_stop_evidence
from speechnexus_gateway.domain.submission import (
    MAX_ORIGINAL_COMMAND_BYTES,
    CleanupState,
    ExecutionErrorCode,
    ExecutionState,
    RecordStop,
    StaleSubmissionVersionError,
    SubmissionIntent,
    SubmissionStoreError,
)
from speechnexus_gateway.domain.terminal import RealtimeTerminalHistory
from speechnexus_gateway.infrastructure.abort_intent_sql import read_realtime_abort_fence
from speechnexus_gateway.infrastructure.cancellation_fence_sql import (
    RealtimeSubmitPin,
    read_realtime_close_mode,
    read_realtime_submit_pin,
)
from speechnexus_gateway.infrastructure.original_command_sql import read_original_request
from speechnexus_gateway.infrastructure.realtime_asr_segment_sql import realtime_asr_stage_handle
from speechnexus_gateway.infrastructure.stop_sql import record_stop_in_transaction
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    _lock_authority_rows,
    from_unix_micros,
    lock_submit_intent,
    read_submit_intent,
    save_submit_intent,
    to_unix_micros,
)

_LEASE_HELD = (
    "l.lease_state IN ('reserved', 'executing', 'stopping') "
    "AND l.cleanup_state <> 'quarantined' AND l.quarantine_observed_at_us IS NULL "
    "AND l.budget_released_at_us IS NULL "
)
_SELECT_CLOSING = (
    "SELECT s.submit_intent_id FROM submit_intents AS s "
    "JOIN admission_leases AS l ON l.lease_id = s.lease_id "
    "AND l.operation_id = s.operation_id AND l.attempt_id = s.attempt_id "
    "WHERE l.pool_id = ? AND l.gateway_id = ? AND l.host_node_id = ? "
    "AND l.budget_released_at_us IS NULL AND s.cleanup_state = 'pending' "
    "AND s.submit_intent_id > ? "
    "AND (EXISTS (SELECT 1 FROM speech_realtime_session_connections AS p "
    "JOIN speech_realtime_session_closures AS c ON c.deployment_id = p.deployment_id "
    "AND c.session_id = p.session_id "
    "WHERE p.operation_id = s.operation_id AND p.attempt_id = s.attempt_id) "
    "OR EXISTS (SELECT 1 FROM gateway_abort_intents AS a "
    "WHERE a.submit_intent_id = s.submit_intent_id)) "
    "ORDER BY s.submit_intent_id"
)
_SELECT_HELD_LEASE = (
    "SELECT l.lease_id FROM admission_leases AS l WHERE l.lease_id = ? AND " + _LEASE_HELD
)
_SELECT_LAST_NATIVE = (
    "SELECT MAX(segment_seq) AS last_seq FROM gateway_realtime_asr_segments "
    "WHERE submit_intent_id = ?"
)
_SELECT_NATIVE_PAGE = (
    "SELECT s.segment_seq, s.stream_id, s.stream_epoch, s.native_request_id, "
    "s.recorded_at_us, t.engine_request_id, t.observed_at_us "
    "FROM gateway_realtime_asr_segments AS s "
    "LEFT JOIN gateway_realtime_asr_segment_terminals AS t "
    "ON t.submit_intent_id = s.submit_intent_id AND t.segment_seq = s.segment_seq "
    "WHERE s.submit_intent_id = ? AND s.segment_seq >= ? AND s.segment_seq < ? "
    "ORDER BY s.segment_seq"
)
_NATIVE_PAGE_SIZE = 512


class RealtimeAsrCloseCursor(SubmitCursor, Protocol):
    def fetchmany(self, size: int) -> list[dict[str, Any]]: ...


def list_closing_realtime_asr_in_transaction(
    cursor: RealtimeAsrCloseCursor,
    *,
    gateway_id: str,
    host_node_id: str,
    limit: int,
    after_submit_intent_id: str | None = None,
) -> tuple[str, ...]:
    """Find candidates for bounded restart and periodic reconciliation."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise ValueError("a realtime ASR close sweep reads between 1 and 500 stages")
    if after_submit_intent_id is not None and (
        not isinstance(after_submit_intent_id, str) or not 1 <= len(after_submit_intent_id) <= 128
    ):
        raise ValueError("a realtime ASR close cursor requires a bounded submit ID")
    cursor.execute(
        _SELECT_CLOSING,
        (ASR_REALTIME_POOL_ID, gateway_id, host_node_id, after_submit_intent_id or ""),
    )
    return tuple(row["submit_intent_id"] for row in cursor.fetchmany(limit))


def _read_terminal_history(
    cursor: SubmitCursor,
    current: SubmissionIntent,
    pin: RealtimeSubmitPin,
    *,
    at: datetime,
) -> tuple[int, RealtimeTerminalHistory | None]:
    """Inspect the full ordered inventory while the close and sends are serialized."""
    submit_intent_id = current.identity.submit_intent_id
    cursor.execute(_SELECT_LAST_NATIVE, (submit_intent_id,))
    last_rows = cursor.fetchall()
    if len(last_rows) != 1:
        raise SubmissionStoreError("the realtime ASR send inventory is unverifiable")
    last_seq = last_rows[0]["last_seq"]
    if last_seq is None:
        return 0, None
    if type(last_seq) is not int or last_seq < 0:
        raise SubmissionStoreError("the realtime ASR send inventory is unverifiable")

    parent_dispatch_us = (
        None if current.dispatched_at is None else to_unix_micros(current.dispatched_at)
    )
    now_us = to_unix_micros(at)
    # Hash exactly the canonical array of response IDs without materializing it.
    responses = hashlib.sha256(b"[")
    count = 0
    pending = False
    observed_at_us = 0
    while count <= last_seq:
        next_page = min(count + _NATIVE_PAGE_SIZE, last_seq + 1)
        cursor.execute(_SELECT_NATIVE_PAGE, (submit_intent_id, count, next_page))
        rows = cursor.fetchall()
        if len(rows) != next_page - count:
            raise SubmissionStoreError("the realtime ASR send inventory is incomplete")
        for row in rows:
            request_id = realtime_asr_request_id(submit_intent_id, count)
            recorded_us = row["recorded_at_us"]
            if (
                row["segment_seq"] != count
                or (row["stream_id"], row["stream_epoch"]) != (pin.stream_id, pin.stream_epoch)
                or row["native_request_id"] != request_id
                or type(recorded_us) is not int
                or parent_dispatch_us is None
                or not parent_dispatch_us <= recorded_us <= now_us
                or (count == 0 and recorded_us != parent_dispatch_us)
            ):
                raise SubmissionStoreError("the realtime ASR send inventory is unverifiable")
            response_id = row["engine_request_id"]
            terminal_us = row["observed_at_us"]
            if response_id is None and terminal_us is None:
                pending = True
            elif (
                response_id != realtime_asr_engine_request_id(request_id)
                or type(terminal_us) is not int
                or not recorded_us <= terminal_us <= now_us
            ):
                raise SubmissionStoreError("the realtime ASR terminal inventory is unverifiable")
            else:
                if count:
                    responses.update(b",")
                responses.update(canonical_json(response_id).encode("utf-8"))
                observed_at_us = max(observed_at_us, terminal_us)
            count += 1
    if pending:
        return count, None
    responses.update(b"]")
    return count, RealtimeTerminalHistory(
        submit_intent_id,
        ASR_REALTIME_POOL_ID,
        count,
        DIGEST_PREFIX + responses.hexdigest(),
        from_unix_micros(observed_at_us),
    )


def finalize_realtime_asr_in_transaction(
    cursor: SubmitCursor,
    submit_intent_id: str,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> SubmissionIntent | None:
    """Append a stop only for a fenced, fully resolved stage of this Gateway."""
    hint = read_submit_intent(cursor, submit_intent_id)
    if hint is None:
        return None
    identity = hint.identity
    if (identity.pool_id, identity.gateway_id, identity.host_node_id) != (
        ASR_REALTIME_POOL_ID,
        gateway_id,
        host_node_id,
    ):
        return None
    # Session close takes the original attempt lock and enters no resource locks.
    # Send, native response, abort receipt and lease release serialize on pool/submit.
    _lock_authority_rows(cursor, identity)
    current = lock_submit_intent(cursor, submit_intent_id)
    if current.identity != identity or current.request_digest != hint.request_digest:
        raise StaleSubmissionVersionError("the original realtime ASR submit changed")
    if current.execution_state.is_terminal:
        return current

    request = read_original_request(cursor, current, max_document_bytes=MAX_ORIGINAL_COMMAND_BYTES)
    pin = read_realtime_submit_pin(cursor, identity, request.request_document)
    mode = (
        "abort"
        if read_realtime_abort_fence(cursor, current)
        else read_realtime_close_mode(cursor, pin)
    )
    if mode is None:
        return None
    cursor.execute(_SELECT_HELD_LEASE, (identity.lease_id,))
    if len(cursor.fetchall()) != 1 or current.cleanup_state is not CleanupState.PENDING:
        return current

    at = clock()
    count, history = _read_terminal_history(cursor, current, pin, at=at)
    if count == 0:
        # The fence prohibits any future send. A pristine submit and empty inventory
        # are the positive no-dispatch proof for the existing release guard.
        current.validate_new()
        expected_version = current.version
        current.mark_not_dispatched_failure(ExecutionErrorCode.GATEWAY_BARRIER_FENCED, at=at)
        save_submit_intent(cursor, current, expected_version=expected_version)
        return current
    if current.engine_request_id != realtime_asr_stage_handle(submit_intent_id):
        raise SubmissionStoreError("the realtime ASR inventory has no original stage handle")
    if history is None:
        return current
    evidence = engine_terminal_stop_evidence(current, history)
    if evidence is None:
        raise SubmissionStoreError("the realtime ASR stop does not cover the original execution")
    state = ExecutionState.ABORTED if mode == "abort" else ExecutionState.SUCCEEDED
    return record_stop_in_transaction(cursor, RecordStop(evidence, state), clock=lambda: at)
