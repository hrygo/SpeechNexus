"""Coordinate one-time native TTS sends and append PCM under the original submit."""

import json
from collections.abc import Callable
from datetime import datetime
from hashlib import sha256
from typing import Any

from speechnexus_gateway.application.realtime_tts_units import (
    RealtimeTtsUnitDispatch,
    RealtimeTtsUnitIntent,
    RealtimeTtsUnitTerminal,
    bind_realtime_tts_parameters,
)
from speechnexus_gateway.domain.canonical import DIGEST_PREFIX
from speechnexus_gateway.domain.output_intervals import (
    AppendInterval,
    MeterKind,
    OutputIntervalRecord,
    OutputIntervalWrite,
    OutputLimitExceededError,
)
from speechnexus_gateway.domain.realtime_stream import (
    TTS_REALTIME_POOL_ID,
    RealtimeStreamIdentity,
    RealtimeTtsClaim,
)
from speechnexus_gateway.domain.submission import (
    ExecutionCleanupPendingError,
    ExecutionState,
    InvalidExecutionRequestError,
    StaleSubmissionVersionError,
    SubmissionIntent,
    SubmissionStoreError,
    SubmitIntentConflictError,
    hard_output_ceiling_samples,
)
from speechnexus_gateway.infrastructure.output_interval_sql import append_interval_in_transaction
from speechnexus_gateway.infrastructure.realtime_stream_sql import (
    lock_realtime_tts_stream_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_tts_text_sql import (
    read_realtime_tts_text_checkpoint,
)
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    lock_submit_intent,
    save_submit_intent,
    to_unix_micros,
)
from speechnexus_portable_sql.realtime_tts_unit import (
    INSERT_REALTIME_TTS_UNIT,
    REALTIME_TTS_UNIT_INSERT_COLUMNS,
)

_SELECT_DELIVERY = (
    "SELECT text_seq, end_sample, recorded_at_us FROM gateway_realtime_tts_stream_deliveries "
    "WHERE submit_intent_id = ?"
)
_INSERT_DELIVERY = (
    "INSERT INTO gateway_realtime_tts_stream_deliveries "
    "(submit_intent_id, text_seq, end_sample, recorded_at_us) VALUES (?, ?, ?, ?)"
)
_SELECT_UNIT = (
    "SELECT submit_intent_id, text_seq, stream_id, stream_epoch, request_id, request_document, "
    "request_digest, policy_digest, start_sample, recorded_at_us "
    "FROM gateway_realtime_tts_units WHERE submit_intent_id = ? AND text_seq = ?"
)
_SELECT_PREVIOUS = (
    "SELECT u.text_seq, u.start_sample, u.policy_digest, u.request_document, t.sample_count "
    "FROM gateway_realtime_tts_units AS u LEFT JOIN gateway_realtime_tts_unit_terminals AS t "
    "ON t.submit_intent_id = u.submit_intent_id AND t.text_seq = u.text_seq "
    "WHERE u.submit_intent_id = ? AND u.text_seq = (SELECT MAX(text_seq) "
    "FROM gateway_realtime_tts_units WHERE submit_intent_id = ?)"
)
_SELECT_LATEST = (
    "SELECT MAX(text_seq) AS text_seq FROM gateway_realtime_tts_units WHERE submit_intent_id = ?"
)
_SELECT_TERMINAL = (
    "SELECT sample_count, sample_rate_hz, observed_at_us FROM gateway_realtime_tts_unit_terminals "
    "WHERE submit_intent_id = ? AND text_seq = ?"
)
_INSERT_TERMINAL = (
    "INSERT INTO gateway_realtime_tts_unit_terminals "
    "(submit_intent_id, text_seq, sample_count, sample_rate_hz, observed_at_us, recorded_at_us) "
    "VALUES (?, ?, ?, ?, ?, ?)"
)
_SELECT_GENERATED = (
    "SELECT CAST(COALESCE(SUM(sample_end - sample_start), 0) AS BIGINT) AS sample_count "
    "FROM output_sample_intervals WHERE submit_intent_id = ? AND operation_id = ? "
    "AND attempt_id = ? AND output_stream_id = ? AND meter_kind = ? "
    "AND sample_start >= ? AND interval_id LIKE ?"
)


def _unit_values(dispatch: RealtimeTtsUnitDispatch) -> dict[str, str | int]:
    unit = dispatch.intent
    document = unit.document()
    return {
        "submit_intent_id": dispatch.opening.submit_intent_id,
        "text_seq": unit.text_seq,
        "stream_id": dispatch.opening.stream_id,
        "stream_epoch": dispatch.opening.stream_epoch,
        "request_id": dispatch.request_id,
        "request_document": document,
        "request_digest": DIGEST_PREFIX + sha256(document.encode("utf-8")).hexdigest(),
        "policy_digest": unit.policy.digest,
        "start_sample": dispatch.sample_start,
        "recorded_at_us": to_unix_micros(dispatch.recorded_at),
    }


def _check_policy(
    current: SubmissionIntent, claim: RealtimeTtsClaim, unit: RealtimeTtsUnitIntent
) -> None:
    command = claim.request.command
    parameters = command.get("parameters") if isinstance(command, dict) else None
    policy = unit.policy
    if not isinstance(parameters, dict):
        raise InvalidExecutionRequestError("the original realtime TTS policy is missing")
    planner = parameters.get("planner")
    max_chars = planner.get("max_chars") if isinstance(planner, dict) else None
    if (
        current.output_stream_id is None
        or policy.config_revision != current.identity.policy_revision_id
        or policy.sample_rate_hz != current.identity.sample_rate_hz
        or policy.sample_rate_hz != claim.profile.sample_rate_hz
        or policy.max_audio_ms > claim.profile.max_output_audio_ms
        or policy != bind_realtime_tts_parameters(policy, parameters)
        or type(max_chars) is not int
        or len(unit.text) > max_chars
    ):
        raise InvalidExecutionRequestError("realtime TTS synthesis differs from the original admit")


def _previous_model(document: str) -> str:
    try:
        model = json.loads(document)["served_model"]
        if not isinstance(model, str):
            raise ValueError
        return model
    except KeyError, TypeError, ValueError, RecursionError:
        raise SubmissionStoreError("the original realtime TTS model is unverifiable") from None


def begin_realtime_tts_unit_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeTtsClaim,
    unit: RealtimeTtsUnitIntent,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> RealtimeTtsUnitDispatch:
    """Write the complete original pending send before the caller may start HTTP."""
    current = lock_realtime_tts_stream_in_transaction(
        cursor, opening, claim, gateway_id=gateway_id, host_node_id=host_node_id, clock=clock
    )
    _check_policy(current, claim, unit)
    submit_id = opening.submit_intent_id
    cursor.execute(_SELECT_PREVIOUS, (submit_id, submit_id))
    rows = cursor.fetchall()
    at = clock()
    if rows:
        previous = rows[0]
        if unit.text_seq <= previous["text_seq"]:
            raise SubmitIntentConflictError("this realtime TTS text sequence cannot dispatch again")
        _require_unsettled_dispatch(current)
        if (
            previous["sample_count"] is None
            or previous["start_sample"] + previous["sample_count"] != current.generated_pcm_samples
        ):
            raise ExecutionCleanupPendingError("the previous realtime TTS request is unresolved")
        if (
            previous["policy_digest"] != unit.policy.digest
            or _previous_model(previous["request_document"]) != unit.served_model
        ):
            raise SubmitIntentConflictError("the effective realtime TTS native policy changed")
    ceiling = hard_output_ceiling_samples(
        max_output_audio_ms=current.identity.max_output_audio_ms,
        sample_rate_hz=current.identity.sample_rate_hz,
    )
    if ceiling is None or current.generated_pcm_samples >= ceiling:
        raise OutputLimitExceededError("the original realtime TTS stage has no remaining samples")
    if not rows:
        expected_version = current.version
        current.mark_realtime_tts_dispatched(at=at)
        save_submit_intent(cursor, current, expected_version=expected_version)
    dispatch = RealtimeTtsUnitDispatch(
        opening, current.request_digest, unit, current.generated_pcm_samples, at
    )
    values = _unit_values(dispatch)
    cursor.execute(
        INSERT_REALTIME_TTS_UNIT,
        tuple(values[column] for column in REALTIME_TTS_UNIT_INSERT_COLUMNS),
    )
    return dispatch


def _require_original_unit(
    cursor: SubmitCursor, dispatch: RealtimeTtsUnitDispatch
) -> tuple[str, int]:
    key = (dispatch.opening.submit_intent_id, dispatch.intent.text_seq)
    cursor.execute(_SELECT_UNIT, key)
    if cursor.fetchall() != [_unit_values(dispatch)]:
        raise SubmitIntentConflictError("the realtime TTS fact disagrees with the original send")
    return key


def _require_latest_unit(cursor: SubmitCursor, key: tuple[str, int]) -> None:
    cursor.execute(_SELECT_LATEST, (key[0],))
    if cursor.fetchall() != [{"text_seq": key[1]}]:
        raise StaleSubmissionVersionError("a later realtime TTS unit owns the sample range")


def _require_unsettled_dispatch(current: SubmissionIntent) -> None:
    if (
        not current.execution_state.holds_capacity
        or current.execution_state is ExecutionState.SUBMITTING
        or current.dispatched_at is None
        or current.engine_request_id is not None
    ):
        raise ExecutionCleanupPendingError("the original realtime TTS dispatch is unavailable")


def append_realtime_tts_pcm_in_transaction(
    cursor: SubmitCursor,
    dispatch: RealtimeTtsUnitDispatch,
    claim: RealtimeTtsClaim,
    start_sample: int,
    sample_count: int,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> OutputIntervalWrite:
    """Use the same submit lock for publication fencing and the generated interval."""
    opening = dispatch.opening
    current = lock_realtime_tts_stream_in_transaction(
        cursor, opening, claim, gateway_id=gateway_id, host_node_id=host_node_id, clock=clock
    )
    if current.request_digest != dispatch.submit_request_digest:
        raise StaleSubmissionVersionError("the realtime TTS PCM does not name the original submit")
    _require_unsettled_dispatch(current)
    key = _require_original_unit(cursor, dispatch)
    _require_latest_unit(cursor, key)
    cursor.execute(_SELECT_TERMINAL, key)
    if cursor.fetchall():
        raise ExecutionCleanupPendingError("the realtime TTS unit has a terminal response")
    if (
        type(sample_count) is not int
        or sample_count <= 0
        or type(start_sample) is not int
        or start_sample < dispatch.sample_start
        or start_sample != current.generated_pcm_samples
        or current.output_stream_id is None
    ):
        raise InvalidExecutionRequestError("realtime TTS PCM must extend the original sample span")
    end_sample = start_sample + sample_count
    if end_sample - dispatch.sample_start > dispatch.intent.max_samples:
        raise OutputLimitExceededError("realtime TTS PCM exceeds the native unit output bound")
    record = OutputIntervalRecord(
        AppendInterval(
            f"{dispatch.request_id}:{start_sample}",
            opening.submit_intent_id,
            current.output_stream_id,
            dispatch.intent.policy.sample_rate_hz,
            MeterKind.GENERATED,
            start_sample,
            end_sample,
        ),
        current.identity,
    )
    return append_interval_in_transaction(cursor, record, clock=clock)


def record_realtime_tts_unit_terminal_in_transaction(
    cursor: SubmitCursor,
    dispatch: RealtimeTtsUnitDispatch,
    terminal: RealtimeTtsUnitTerminal,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> None:
    """Append the authenticated response's done fact without asserting stage stop."""
    opening = dispatch.opening
    dispatch_time = to_unix_micros(dispatch.recorded_at)
    try:
        observed = to_unix_micros(terminal.observed_at)
    except AttributeError, ValueError:
        raise InvalidExecutionRequestError(
            "native done has no valid TTS observation time"
        ) from None
    if (
        terminal.request_id != dispatch.request_id
        or type(terminal.sample_rate_hz) is not int
        or terminal.sample_rate_hz != dispatch.intent.policy.sample_rate_hz
        or terminal.policy_digest != dispatch.intent.policy.digest
        or type(terminal.sample_count) is not int
        or not 1 <= terminal.sample_count <= dispatch.intent.max_samples
        or observed <= 0
    ):
        raise InvalidExecutionRequestError("native done does not match the original TTS unit")
    current = lock_submit_intent(cursor, opening.submit_intent_id)
    identity = current.identity
    if (
        identity.pool_id != TTS_REALTIME_POOL_ID
        or (identity.gateway_id, identity.host_node_id) != (gateway_id, host_node_id)
        or (identity.operation_id, identity.attempt_id, identity.fencing_token)
        != (opening.operation_id, opening.attempt_id, opening.fencing_token)
        or current.request_digest != dispatch.submit_request_digest
    ):
        raise StaleSubmissionVersionError("native done does not name the original TTS submit")
    key = _require_original_unit(cursor, dispatch)
    cursor.execute(_SELECT_TERMINAL, key)
    previous = cursor.fetchall()
    if previous:
        if previous != [
            {
                "sample_count": terminal.sample_count,
                "sample_rate_hz": terminal.sample_rate_hz,
                "observed_at_us": observed,
            }
        ]:
            raise SubmitIntentConflictError("another native done response owns this TTS unit")
        return
    _require_unsettled_dispatch(current)
    _require_latest_unit(cursor, key)
    recorded = to_unix_micros(clock())
    if recorded < dispatch_time:
        raise SubmissionStoreError("the terminal transaction clock predates the original TTS send")
    if current.generated_pcm_samples != dispatch.sample_start + terminal.sample_count:
        raise InvalidExecutionRequestError(
            "native done does not match the generated TTS sample span"
        )
    cursor.execute(
        _SELECT_GENERATED,
        (
            opening.submit_intent_id,
            identity.operation_id,
            identity.attempt_id,
            current.output_stream_id,
            MeterKind.GENERATED.value,
            dispatch.sample_start,
            f"{dispatch.request_id}:%",
        ),
    )
    if cursor.fetchall() != [{"sample_count": terminal.sample_count}]:
        raise InvalidExecutionRequestError("native done lacks matching generated TTS intervals")
    cursor.execute(
        _INSERT_TERMINAL, (*key, terminal.sample_count, terminal.sample_rate_hz, observed, recorded)
    )


def read_realtime_tts_delivery(cursor: SubmitCursor, submit_id: str) -> dict[str, Any] | None:
    cursor.execute(_SELECT_DELIVERY, (submit_id,))
    rows = cursor.fetchall()
    if len(rows) > 1:
        raise SubmissionStoreError("the completed TTS delivery is unverifiable")
    return rows[0] if rows else None


def complete_realtime_tts_delivery_in_transaction(
    cursor: SubmitCursor,
    claim: RealtimeTtsClaim,
    *,
    text_seq: int,
    end_sample: int,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> None:
    """Record the peer's final acknowledged sample after the finished text queue drained."""
    current = lock_realtime_tts_stream_in_transaction(
        cursor,
        claim.opening,
        claim,
        gateway_id=gateway_id,
        host_node_id=host_node_id,
        clock=clock,
        completing_delivery=True,
    )
    _require_unsettled_dispatch(current)
    submit_id = current.identity.submit_intent_id
    checkpoint = read_realtime_tts_text_checkpoint(cursor, submit_id)
    if (
        checkpoint is None
        or not checkpoint.finished
        or checkpoint.text_seq != text_seq
        or type(end_sample) is not int
        or end_sample <= 0
        or end_sample != current.generated_pcm_samples
    ):
        raise InvalidExecutionRequestError("drained TTS output differs from the original finish")
    delivery = read_realtime_tts_delivery(cursor, submit_id)
    if delivery is not None:
        if (delivery["text_seq"], delivery["end_sample"]) != (text_seq, end_sample):
            raise SubmitIntentConflictError("another fact owns the completed TTS delivery")
        return
    cursor.execute(_INSERT_DELIVERY, (submit_id, text_seq, end_sample, to_unix_micros(clock())))
