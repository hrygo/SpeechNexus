"""Settle a sealed realtime TTS stage from its original send and delivery facts."""

import hashlib
from collections.abc import Callable
from datetime import datetime
from typing import cast

from speechnexus_gateway.application.realtime_tts_units import realtime_tts_unit_request_id
from speechnexus_gateway.application.recover_executions import MAX_SWEEP_LIMIT
from speechnexus_gateway.domain.canonical import DIGEST_PREFIX, canonical_json
from speechnexus_gateway.domain.realtime_stream import TTS_REALTIME_POOL_ID, RealtimeStreamIdentity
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
    read_realtime_tts_cancellation,
    read_realtime_tts_profile,
)
from speechnexus_gateway.infrastructure.original_command_sql import read_original_request
from speechnexus_gateway.infrastructure.realtime_asr_close_sql import RealtimeAsrCloseCursor
from speechnexus_gateway.infrastructure.realtime_tts_text_sql import (
    read_realtime_tts_text_checkpoint,
)
from speechnexus_gateway.infrastructure.realtime_tts_unit_sql import read_realtime_tts_delivery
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

# The unique lease is a discovery hint. Finalization checks the full original pin
# and cancellation fact while holding the attempt lock.
_SELECT_CLOSING = (
    "SELECT s.submit_intent_id FROM submit_intents AS s "
    "JOIN admission_leases AS l ON l.lease_id = s.lease_id "
    "AND l.operation_id = s.operation_id AND l.attempt_id = s.attempt_id "
    "JOIN speech_realtime_session_connections AS p ON p.operation_id = s.operation_id "
    "AND p.attempt_id = s.attempt_id "
    "WHERE l.pool_id = ? AND l.gateway_id = ? AND l.host_node_id = ? "
    "AND l.budget_released_at_us IS NULL AND s.cleanup_state = 'pending' "
    "AND s.submit_intent_id > ? "
    "AND (EXISTS (SELECT 1 FROM speech_realtime_session_closures AS c "
    "WHERE c.deployment_id = p.deployment_id AND c.session_id = p.session_id) "
    "OR EXISTS (SELECT 1 FROM gateway_abort_intents AS a "
    "WHERE a.submit_intent_id = s.submit_intent_id) "
    "OR EXISTS (SELECT 1 FROM speech_realtime_tts_cancellations AS t "
    "WHERE t.lease_id = l.lease_id)) "
    "ORDER BY s.submit_intent_id"
)
_SELECT_UNITS = (
    "SELECT EXISTS (SELECT 1 FROM gateway_realtime_tts_units WHERE submit_intent_id = ?) "
    "AS units_exist"
)
_SELECT_NATIVE_PAGE = (
    "SELECT u.text_seq, u.stream_id, u.stream_epoch, u.request_id, u.start_sample, "
    "u.recorded_at_us, r.observed_at_us, t.sample_count, t.sample_rate_hz "
    "FROM gateway_realtime_tts_units AS u "
    "LEFT JOIN gateway_realtime_tts_unit_retirements AS r "
    "ON r.submit_intent_id = u.submit_intent_id AND r.text_seq = u.text_seq "
    "LEFT JOIN gateway_realtime_tts_unit_terminals AS t "
    "ON t.submit_intent_id = u.submit_intent_id AND t.text_seq = u.text_seq "
    "WHERE u.submit_intent_id = ? ORDER BY u.text_seq"
)
_PAGE_SIZE = 512


def _read_retired_inventory(
    cursor: SubmitCursor,
    current: SubmissionIntent,
    pin: RealtimeSubmitPin,
    *,
    dispatched_at_us: int,
    now_us: int,
    drained: bool,
) -> RealtimeTerminalHistory | None:
    """Check every permit in the sealed original stream before forming stop evidence."""
    identity = current.identity
    opening = RealtimeStreamIdentity(
        identity.submit_intent_id,
        identity.operation_id,
        identity.attempt_id,
        pin.stream_id,
        pin.stream_epoch,
        identity.fencing_token,
    )
    responses = hashlib.sha256(b"[")
    count = 0
    latest_retirement = 0
    previous_seq = -1
    complete_samples = 0
    incomplete_unit = False
    cursor.execute(_SELECT_NATIVE_PAGE, (opening.submit_intent_id,))
    pages = cast(RealtimeAsrCloseCursor, cursor)
    while rows := pages.fetchmany(_PAGE_SIZE):
        for row in rows:
            seq = row["text_seq"]
            recorded = row["recorded_at_us"]
            if (
                type(seq) is not int
                or seq <= previous_seq
                or (row["stream_id"], row["stream_epoch"])
                != (opening.stream_id, opening.stream_epoch)
                or row["request_id"] != realtime_tts_unit_request_id(opening, seq)
                or type(recorded) is not int
                or not dispatched_at_us <= recorded <= now_us
                or (count == 0 and recorded != dispatched_at_us)
                or row["start_sample"] != complete_samples
                or incomplete_unit
            ):
                raise SubmissionStoreError("the original TTS send inventory is unverifiable")
            retired = row["observed_at_us"]
            if retired is None:
                return None
            if type(retired) is not int or not recorded <= retired <= now_us:
                raise SubmissionStoreError("the original TTS retirement is unverifiable")

            sample_count = row["sample_count"]
            if sample_count is None:
                if drained:
                    return None
                incomplete_unit = True
            elif (
                type(sample_count) is not int
                or sample_count <= 0
                or (row["sample_rate_hz"] != identity.sample_rate_hz)
            ):
                raise SubmissionStoreError("the original TTS terminal samples are unverifiable")
            else:
                complete_samples += sample_count
            if count:
                responses.update(b",")
            responses.update(canonical_json(row["request_id"]).encode("utf-8"))
            count += 1
            previous_seq = seq
            latest_retirement = max(latest_retirement, retired)
    if (
        not count
        or complete_samples > current.generated_pcm_samples
        or (not incomplete_unit and complete_samples != current.generated_pcm_samples)
    ):
        raise SubmissionStoreError("the original TTS inventory disagrees with the output ledger")
    responses.update(b"]")
    return RealtimeTerminalHistory(
        opening.submit_intent_id,
        TTS_REALTIME_POOL_ID,
        count,
        DIGEST_PREFIX + responses.hexdigest(),
        from_unix_micros(latest_retirement),
    )


def list_closing_realtime_tts_in_transaction(
    cursor: SubmitCursor,
    *,
    gateway_id: str,
    host_node_id: str,
    limit: int,
    after_submit_intent_id: str | None = None,
) -> tuple[str, ...]:
    """Read one page of closed stages bound to this Gateway's original node."""
    if type(limit) is not int or not 1 <= limit <= MAX_SWEEP_LIMIT:
        raise ValueError("a realtime TTS close sweep requires a bounded page")
    if after_submit_intent_id is not None and (
        not isinstance(after_submit_intent_id, str) or not 1 <= len(after_submit_intent_id) <= 128
    ):
        raise ValueError("a realtime TTS close cursor requires a bounded submit ID")
    cursor.execute(
        _SELECT_CLOSING,
        (TTS_REALTIME_POOL_ID, gateway_id, host_node_id, after_submit_intent_id or ""),
    )
    rows = cast(RealtimeAsrCloseCursor, cursor).fetchmany(limit)
    return tuple(row["submit_intent_id"] for row in rows)


def finalize_realtime_tts_in_transaction(
    cursor: SubmitCursor,
    submit_intent_id: str,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> SubmissionIntent | None:
    """Close only the original, fenced stage with verified retirement or no dispatch."""
    hint = read_submit_intent(cursor, submit_intent_id)
    if hint is None:
        return None
    identity = hint.identity
    if (identity.pool_id, identity.gateway_id, identity.host_node_id) != (
        TTS_REALTIME_POOL_ID,
        gateway_id,
        host_node_id,
    ):
        return None

    # The session owner closes under the original attempt lock. Send permits acquire
    # that lock and the original submit lock, which also serializes abort receipts.
    _lock_authority_rows(cursor, identity)
    current = lock_submit_intent(cursor, submit_intent_id)
    if current.identity != identity or current.request_digest != hint.request_digest:
        raise StaleSubmissionVersionError("the original realtime TTS submit changed")
    if current.execution_state.is_terminal:
        return current

    request = read_original_request(cursor, current, max_document_bytes=MAX_ORIGINAL_COMMAND_BYTES)
    pin = read_realtime_submit_pin(cursor, identity, request.request_document)
    read_realtime_tts_profile(cursor, identity, pin)
    mode = (
        "abort"
        if read_realtime_abort_fence(cursor, current)
        or read_realtime_tts_cancellation(cursor, pin, identity)
        else read_realtime_close_mode(cursor, pin)
    )
    if mode is None:
        return None

    cursor.execute(_SELECT_UNITS, (submit_intent_id,))
    rows = cursor.fetchall()
    if len(rows) != 1 or type(rows[0]["units_exist"]) is not bool:
        raise SubmissionStoreError("the realtime TTS send inventory is unverifiable")
    if rows[0]["units_exist"]:
        if current.dispatched_at is None:
            raise SubmissionStoreError("realtime TTS send history is missing its dispatch marker")
        if current.cleanup_state is not CleanupState.PENDING:
            return current
        at = clock()
        now_us = to_unix_micros(at)
        dispatched_at_us = to_unix_micros(current.dispatched_at)
        if mode == "drain":
            delivery = read_realtime_tts_delivery(cursor, submit_intent_id)
            if delivery is None:
                return current
            checkpoint = read_realtime_tts_text_checkpoint(cursor, submit_intent_id)
            if (
                checkpoint is None
                or not checkpoint.finished
                or delivery["text_seq"] != checkpoint.text_seq
                or not 0 < delivery["end_sample"] == current.generated_pcm_samples
                or not dispatched_at_us <= delivery["recorded_at_us"] <= now_us
            ):
                raise SubmissionStoreError("the completed TTS delivery is unverifiable")
        history = _read_retired_inventory(
            cursor,
            current,
            pin,
            dispatched_at_us=dispatched_at_us,
            now_us=now_us,
            drained=mode == "drain",
        )
        if history is None:
            return current
        evidence = engine_terminal_stop_evidence(current, history)
        if evidence is None:
            raise SubmissionStoreError(
                "the realtime TTS stop does not cover the original execution"
            )
        state = ExecutionState.SUCCEEDED if mode == "drain" else ExecutionState.ABORTED
        return record_stop_in_transaction(cursor, RecordStop(evidence, state), clock=lambda: at)
    if current.dispatched_at is not None or current.cleanup_state is not CleanupState.PENDING:
        # Missing send rows never overturn a parent marker or an unknown outcome.
        return current
    current.validate_new()
    expected_version = current.version
    current.mark_not_dispatched_failure(ExecutionErrorCode.GATEWAY_BARRIER_FENCED, at=clock())
    save_submit_intent(cursor, current, expected_version=expected_version)
    return current
