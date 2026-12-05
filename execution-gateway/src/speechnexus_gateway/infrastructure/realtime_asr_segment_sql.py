"""Append native ASR send intents and terminal facts under the original submit lock."""

from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from typing import cast

from speechnexus_gateway.application.realtime_asr_segments import (
    RealtimeAsrSegmentDispatch,
    RealtimeAsrSegmentIntent,
    realtime_asr_native_sample_count,
)
from speechnexus_gateway.domain.canonical import (
    DIGEST_PREFIX,
    JsonValue,
    canonical_json,
    command_digest,
)
from speechnexus_gateway.domain.realtime_stream import (
    ASR_REALTIME_POOL_ID,
    RealtimeStreamClaim,
    RealtimeStreamIdentity,
)
from speechnexus_gateway.domain.submission import (
    ExecutionCleanupPendingError,
    ExecutionState,
    InvalidExecutionRequestError,
    StaleSubmissionVersionError,
    SubmissionStoreError,
    SubmitIntentConflictError,
    verify_submit_eligibility,
)
from speechnexus_gateway.infrastructure.realtime_stream_sql import (
    lock_realtime_asr_final_in_transaction,
    lock_realtime_stream_in_transaction,
)
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    lock_submit_intent,
    save_submit_intent,
    to_unix_micros,
)

_SELECT_PREVIOUS = (
    "SELECT s.segment_seq, s.start_sample, s.end_sample, s.served_model, s.policy_digest, "
    "t.engine_request_id "
    "FROM gateway_realtime_asr_segments AS s "
    "LEFT JOIN gateway_realtime_asr_segment_terminals AS t "
    "ON t.submit_intent_id = s.submit_intent_id AND t.segment_seq = s.segment_seq "
    "WHERE s.submit_intent_id = ? AND s.segment_seq = ("
    "SELECT MAX(segment_seq) FROM gateway_realtime_asr_segments WHERE submit_intent_id = ?)"
)
_INSERT_INTENT = (
    "INSERT INTO gateway_realtime_asr_segments (submit_intent_id, segment_seq, stream_id, "
    "stream_epoch, start_sample, end_sample, sample_rate_hz, wire_pcm_digest, native_pcm_digest, "
    "native_sample_count, native_request_id, served_model, policy_document, policy_digest, "
    "recorded_at_us) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_SELECT_INTENT = (
    "SELECT submit_intent_id, segment_seq, stream_id, stream_epoch, start_sample, end_sample, "
    "sample_rate_hz, wire_pcm_digest, native_pcm_digest, native_sample_count, native_request_id, "
    "served_model, policy_document, policy_digest, recorded_at_us "
    "FROM gateway_realtime_asr_segments WHERE submit_intent_id = ? AND segment_seq = ?"
)
_SELECT_TERMINAL = (
    "SELECT engine_request_id FROM gateway_realtime_asr_segment_terminals "
    "WHERE submit_intent_id = ? AND segment_seq = ?"
)
_INSERT_TERMINAL = (
    "INSERT INTO gateway_realtime_asr_segment_terminals "
    "(submit_intent_id, segment_seq, engine_request_id, observed_at_us) VALUES (?, ?, ?, ?)"
)


def realtime_asr_stage_handle(submit_intent_id: str) -> str:
    # The parent handle identifies the Gateway's stage. The native response IDs
    # belong to individual segments and cannot replace this immutable handle.
    digest = command_digest(["realtime-asr-stage/v1", submit_intent_id])
    return "realtime-stage-" + digest.removeprefix(DIGEST_PREFIX)


def _intent_values(dispatch: RealtimeAsrSegmentDispatch) -> dict[str, str | int]:
    segment = dispatch.intent
    # Keep the ordered immutable row compatible with _INSERT_INTENT and exact readback.
    return {
        "submit_intent_id": dispatch.opening.submit_intent_id,
        "segment_seq": segment.segment_seq,
        "stream_id": dispatch.opening.stream_id,
        "stream_epoch": dispatch.opening.stream_epoch,
        "start_sample": segment.start_sample,
        "end_sample": segment.end_sample,
        "sample_rate_hz": segment.sample_rate_hz,
        "wire_pcm_digest": segment.wire_pcm_digest,
        "native_pcm_digest": segment.native_pcm_digest,
        "native_sample_count": segment.native_sample_count,
        "native_request_id": dispatch.request_id,
        "served_model": segment.served_model,
        "policy_document": canonical_json(cast(JsonValue, asdict(segment.policy))),
        "policy_digest": segment.policy.digest,
        "recorded_at_us": to_unix_micros(dispatch.recorded_at),
    }


def _check_segment_parameters(
    claim: RealtimeStreamClaim, segment: RealtimeAsrSegmentIntent
) -> None:
    command = claim.request.command
    parameters = command.get("parameters") if isinstance(command, dict) else None
    deadline_ms = parameters.get("final_deadline_ms") if isinstance(parameters, dict) else None
    pcm = claim.pcm
    wire_samples = segment.end_sample - segment.start_sample
    if (
        segment.sample_rate_hz != pcm.sample_rate_hz
        or segment.end_sample > pcm.samples(pcm.max_session_duration_ms)
        or wire_samples > pcm.samples(pcm.max_segment_ms)
        or segment.native_sample_count
        != realtime_asr_native_sample_count(wire_samples, pcm.sample_rate_hz)
        or not isinstance(parameters, dict)
        or parameters.get("prompt", "") is not None
        or segment.policy.config_revision != claim.request.identity.policy_revision_id
        or segment.policy.language != parameters.get("language")
        or segment.policy.temperature != parameters.get("temperature")
        or type(deadline_ms) is not int
        or segment.policy.timeout_seconds != deadline_ms / 1000
    ):
        raise InvalidExecutionRequestError("realtime ASR segment disagrees with the original admit")


def begin_realtime_asr_segment_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeStreamClaim,
    segment: RealtimeAsrSegmentIntent,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> RealtimeAsrSegmentDispatch:
    current, facts = lock_realtime_stream_in_transaction(
        cursor, opening, claim, gateway_id=gateway_id, host_node_id=host_node_id
    )
    _check_segment_parameters(claim, segment)
    interval = claim.preview_interval_samples
    if interval is not None and segment.end_sample - segment.start_sample < interval:
        raise InvalidExecutionRequestError(
            "realtime ASR preview is shorter than its admitted interval"
        )
    cursor.execute(_SELECT_PREVIOUS, (opening.submit_intent_id, opening.submit_intent_id))
    rows = cursor.fetchall()
    previous = rows[0] if rows else None
    next_seq = 0 if previous is None else previous["segment_seq"] + 1
    if segment.segment_seq < next_seq:
        raise SubmitIntentConflictError("this realtime ASR segment already owns its send intent")
    if segment.segment_seq != next_seq:
        raise InvalidExecutionRequestError("realtime ASR segment sequence has a gap")
    handle = realtime_asr_stage_handle(opening.submit_intent_id)
    if previous is not None:
        if current.engine_request_id != handle or previous["engine_request_id"] is None:
            raise ExecutionCleanupPendingError("the previous realtime ASR request is unresolved")
        if segment.start_sample < previous["end_sample"]:
            if interval is None:
                raise InvalidExecutionRequestError(
                    "realtime ASR segment overlaps a committed range"
                )
            if (
                segment.start_sample != previous["start_sample"]
                or segment.end_sample - previous["end_sample"] < interval
            ):
                raise InvalidExecutionRequestError(
                    "realtime ASR preview must extend the original prefix by its admitted interval"
                )
        if (segment.served_model, segment.policy.digest) != (
            previous["served_model"],
            previous["policy_digest"],
        ):
            raise SubmitIntentConflictError("the effective realtime ASR native policy changed")
    elif current.execution_state is not ExecutionState.SUBMITTING:
        raise ExecutionCleanupPendingError("realtime ASR execution has another dispatch history")

    at = clock()
    verify_submit_eligibility(current.identity, facts, now=at)
    if previous is None:
        expected_version = current.version
        current.mark_dispatched(handle, at=at)
        save_submit_intent(cursor, current, expected_version=expected_version)
    dispatch = RealtimeAsrSegmentDispatch(opening, current.request_digest, segment, at)
    cursor.execute(_INSERT_INTENT, tuple(_intent_values(dispatch).values()))
    return dispatch


def record_realtime_asr_segment_terminal_in_transaction(
    cursor: SubmitCursor,
    dispatch: RealtimeAsrSegmentDispatch,
    *,
    engine_request_id: str,
    policy_digest: str,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> None:
    opening = dispatch.opening
    if (
        engine_request_id != dispatch.engine_request_id
        or policy_digest != dispatch.intent.policy.digest
    ):
        raise InvalidExecutionRequestError(
            "native terminal response belongs to another ASR segment"
        )
    current = lock_submit_intent(cursor, opening.submit_intent_id)
    identity = current.identity
    if (
        identity.pool_id != ASR_REALTIME_POOL_ID
        or (identity.gateway_id, identity.host_node_id) != (gateway_id, host_node_id)
        or (identity.operation_id, identity.attempt_id, identity.fencing_token)
        != (opening.operation_id, opening.attempt_id, opening.fencing_token)
        or current.request_digest != dispatch.submit_request_digest
        or current.engine_request_id != realtime_asr_stage_handle(opening.submit_intent_id)
    ):
        raise StaleSubmissionVersionError(
            "native terminal response does not name the original ASR submit"
        )

    key = _require_original_segment(cursor, dispatch)
    cursor.execute(_SELECT_TERMINAL, key)
    terminal = cursor.fetchall()
    if terminal:
        if terminal != [{"engine_request_id": engine_request_id}]:
            raise SubmitIntentConflictError("another terminal response owns the ASR segment")
        return
    at_us = to_unix_micros(clock())
    if at_us < to_unix_micros(dispatch.recorded_at):
        raise SubmissionStoreError("native terminal response predates the durable ASR intent")
    cursor.execute(_INSERT_TERMINAL, (*key, engine_request_id, at_us))


def _require_original_segment(
    cursor: SubmitCursor, dispatch: RealtimeAsrSegmentDispatch
) -> tuple[str, int]:
    key = (dispatch.opening.submit_intent_id, dispatch.intent.segment_seq)
    cursor.execute(_SELECT_INTENT, key)
    if cursor.fetchall() != [_intent_values(dispatch)]:
        raise SubmitIntentConflictError(
            "native terminal response disagrees with the durable ASR intent"
        )
    return key


def check_realtime_asr_final_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeStreamClaim,
    dispatch: RealtimeAsrSegmentDispatch,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
    draining: bool,
) -> bool:
    """Authorize relay of exactly one already-recorded native terminal."""
    current, close_after = lock_realtime_asr_final_in_transaction(
        cursor,
        opening,
        claim,
        gateway_id=gateway_id,
        host_node_id=host_node_id,
        clock=clock,
        draining=draining,
    )
    if (
        opening != dispatch.opening
        or current.request_digest != dispatch.submit_request_digest
        or current.engine_request_id != realtime_asr_stage_handle(opening.submit_intent_id)
    ):
        raise StaleSubmissionVersionError("ASR final does not name the original dispatch")
    key = _require_original_segment(cursor, dispatch)
    cursor.execute(_SELECT_TERMINAL, key)
    if cursor.fetchall() != [{"engine_request_id": dispatch.engine_request_id}]:
        raise SubmitIntentConflictError("the matching native ASR terminal is unavailable")
    return close_after
