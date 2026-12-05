"""Claim realtime transport under the original submit authority and close fence."""

from collections.abc import Callable
from datetime import datetime
from typing import Literal

from speechnexus_gateway.domain.realtime_stream import (
    ASR_REALTIME_POOL_ID,
    TTS_REALTIME_POOL_ID,
    RealtimePcmAdmission,
    RealtimePcmFormatError,
    RealtimeStreamClaim,
    RealtimeStreamDrainingError,
    RealtimeStreamIdentity,
    RealtimeTtsClaim,
)
from speechnexus_gateway.domain.submission import (
    MAX_ORIGINAL_COMMAND_BYTES,
    CleanupState,
    ExecutionCleanupPendingError,
    ExecutionState,
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    LeaseFacts,
    StaleFencingTokenError,
    StaleSubmissionVersionError,
    StopEvidenceKind,
    SubmissionIdentity,
    SubmissionIntent,
    SubmissionStoreError,
    SubmitIntentConflictError,
    SubmitRequest,
    verify_result_eligibility,
    verify_submit_eligibility,
    verify_submit_identity,
)
from speechnexus_gateway.infrastructure.binding_disable_guard import check_binding, lock_binding
from speechnexus_gateway.infrastructure.cancellation_fence_sql import (
    RealtimeSubmitPin,
    read_realtime_close_mode,
    read_realtime_submit_pin,
    read_realtime_tts_cancellation,
    read_realtime_tts_profile,
)
from speechnexus_gateway.infrastructure.original_command_sql import read_original_request
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    _lock_authority_rows,
    _read_lease_facts,
    _read_sealed_min_fencing_token,
    lock_submit_intent,
    read_submit_intent,
    to_unix_micros,
)
from speechnexus_portable_sql.realtime_fence import LOCK_ADMISSION_ATTEMPT

_SELECT_ABORT_RECEIPT = (
    "SELECT submit_intent_id FROM gateway_abort_intents WHERE submit_intent_id = ?"
)
_SELECT_CLAIM = (
    "SELECT submit_intent_id FROM gateway_realtime_stream_claims WHERE submit_intent_id = ?"
)
_INSERT_CLAIM = (
    "INSERT INTO gateway_realtime_stream_claims (submit_intent_id, claimed_at_us) VALUES (?, ?)"
)
_SELECT_PCM_ADMISSION = (
    "SELECT stage_role, encoding, sample_rate_hz, channels, input_credit_samples, "
    "max_message_bytes, max_input_chunk_ms, max_segment_ms, max_session_duration_ms "
    "FROM gateway_realtime_pcm_profiles WHERE lease_id = ?"
)


def _lock_realtime_submit(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    *,
    gateway_id: str,
    host_node_id: str,
    pool_id: str = ASR_REALTIME_POOL_ID,
) -> SubmissionIntent:
    hint = read_submit_intent(cursor, opening.submit_intent_id)
    if hint is None:
        raise SubmissionStoreError("the prepared realtime submit is unavailable")
    identity = hint.identity
    if (
        identity.pool_id != pool_id
        or (identity.gateway_id, identity.host_node_id) != (gateway_id, host_node_id)
        or (identity.operation_id, identity.attempt_id)
        != (opening.operation_id, opening.attempt_id)
    ):
        raise InvalidExecutionRequestError(
            "stream open does not name this gateway's original submit"
        )
    if opening.fencing_token != identity.fencing_token:
        raise StaleFencingTokenError("stream open does not carry the original fencing token")

    binding_id, revision = lock_binding(cursor, identity.binding_revision_id)
    check_binding(cursor, binding_id, revision, identity.binding_revision_id)
    _lock_authority_rows(cursor, identity)
    current = lock_submit_intent(cursor, identity.submit_intent_id)
    if current.identity != identity or current.request_digest != hint.request_digest:
        raise StaleSubmissionVersionError("the original realtime submit changed")
    if current.refused_before_execution:
        raise GatewayBarrierFencedError("a durable cancellation fence forbids realtime streaming")
    return current


def _read_realtime_authority(
    cursor: SubmitCursor, opening: RealtimeStreamIdentity, current: SubmissionIntent
) -> tuple[SubmitRequest, RealtimeSubmitPin, LeaseFacts]:
    identity = current.identity
    request, pin, mode = _read_stream_pin_and_close(cursor, opening, current)
    if mode == "drain":
        raise RealtimeStreamDrainingError("a durable drain forbids new realtime media")
    if mode is not None:
        raise GatewayBarrierFencedError("a durable session closure forbids realtime streaming")
    facts = _read_lease_facts(cursor, identity.lease_id)
    verify_submit_identity(
        identity,
        facts,
        sealed_min_fencing_token=_read_sealed_min_fencing_token(cursor, identity),
    )
    return request, pin, facts


def _read_stream_pin_and_close(
    cursor: SubmitCursor, opening: RealtimeStreamIdentity, current: SubmissionIntent
) -> tuple[SubmitRequest, RealtimeSubmitPin, Literal["drain", "abort"] | None]:
    identity = current.identity
    request = read_original_request(cursor, current, max_document_bytes=MAX_ORIGINAL_COMMAND_BYTES)
    pin = read_realtime_submit_pin(
        cursor,
        identity,
        request.request_document,
        expected_stream=(opening.stream_id, opening.stream_epoch),
    )

    # Abort acceptance takes the same submit row lock before writing its receipt.
    cursor.execute(_SELECT_ABORT_RECEIPT, (identity.submit_intent_id,))
    if cursor.fetchall():
        raise GatewayBarrierFencedError("a durable abort receipt forbids realtime streaming")
    _require_realtime_tts_lane_open(cursor, pin, identity)
    return request, pin, read_realtime_close_mode(cursor, pin)


def _require_realtime_tts_lane_open(
    cursor: SubmitCursor, pin: RealtimeSubmitPin, identity: SubmissionIdentity
) -> None:
    if read_realtime_tts_cancellation(cursor, pin, identity):
        raise GatewayBarrierFencedError("a durable TTS cancellation forbids realtime streaming")


def check_realtime_tts_delivery_in_transaction(
    cursor: SubmitCursor, claim: RealtimeTtsClaim
) -> None:
    """Recheck the independent TTS fence for PCM already admitted and metered."""
    identity = claim.request.identity
    # This path authorizes only buffered delivery. The existing stream guards
    # have already admitted and metered the PCM under the full authority locks.
    cursor.execute(LOCK_ADMISSION_ATTEMPT, (identity.operation_id, identity.attempt_id))
    if len(cursor.fetchall()) != 1:
        raise SubmissionStoreError("the original realtime TTS attempt is unavailable")
    pin = read_realtime_submit_pin(
        cursor,
        identity,
        claim.request.request_document,
        expected_stream=(claim.opening.stream_id, claim.opening.stream_epoch),
    )
    _require_realtime_tts_lane_open(cursor, pin, identity)


def _claim_exists(cursor: SubmitCursor, submit_intent_id: str) -> bool:
    cursor.execute(_SELECT_CLAIM, (submit_intent_id,))
    return bool(cursor.fetchall())


def _ensure_claimable(current: SubmissionIntent) -> None:
    try:
        current.validate_new()
    except InvalidExecutionRequestError:
        raise ExecutionCleanupPendingError(
            "the original realtime submit cannot open a stream"
        ) from None


def _check_claim(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claimed_opening: RealtimeStreamIdentity,
    request: SubmitRequest,
    claimed_request: SubmitRequest,
) -> None:
    if request != claimed_request or opening != claimed_opening:
        raise StaleSubmissionVersionError("the original realtime stream request changed")
    if not _claim_exists(cursor, opening.submit_intent_id):
        raise SubmissionStoreError("the original realtime stream claim is unavailable")


def _verify_claim(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeStreamClaim,
    request: SubmitRequest,
) -> None:
    _check_claim(cursor, opening, claim.opening, request, claim.request)
    if _read_pcm_admission(cursor, request) != claim.pcm:
        raise StaleSubmissionVersionError("the original realtime PCM admission changed")


def _read_pcm_admission(cursor: SubmitCursor, request: SubmitRequest) -> RealtimePcmAdmission:
    cursor.execute(_SELECT_PCM_ADMISSION, (request.identity.lease_id,))
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise SubmissionStoreError("the original realtime PCM admission is unavailable")
    row = rows[0]
    try:
        pcm = RealtimePcmAdmission(
            stage_role=row["stage_role"],
            encoding=row["encoding"],
            sample_rate_hz=row["sample_rate_hz"],
            channels=row["channels"],
            input_credit_samples=row["input_credit_samples"],
            max_message_bytes=row["max_message_bytes"],
            max_input_chunk_ms=row["max_input_chunk_ms"],
            max_segment_ms=row["max_segment_ms"],
            max_session_duration_ms=row["max_session_duration_ms"],
        )
    except KeyError, TypeError, ValueError:
        raise SubmissionStoreError("the original realtime PCM admission is unverifiable") from None
    if not isinstance(request.command, dict) or request.command.get("stage_role") != pcm.stage_role:
        raise InvalidExecutionRequestError("the prepared stage role differs from its admission")
    parameters = request.command.get("parameters")
    if not isinstance(parameters, dict) or parameters.get("max_segment_ms") != pcm.max_segment_ms:
        raise InvalidExecutionRequestError("the prepared segment limit differs from its admission")
    return pcm


def claim_realtime_stream_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
    pcm_sample_rate_hz: int | None = None,
    required_stage_role: str | None = None,
    validate_request: Callable[[SubmitRequest], None] | None = None,
) -> RealtimeStreamClaim:
    """Claim the unobserved prepare without recording native dispatch evidence."""
    current = _lock_realtime_submit(
        cursor, opening, gateway_id=gateway_id, host_node_id=host_node_id
    )
    _ensure_claimable(current)
    request, _, facts = _read_realtime_authority(cursor, opening, current)
    if _claim_exists(cursor, opening.submit_intent_id):
        raise SubmitIntentConflictError("the original realtime submit already owns a stream")
    pcm = _read_pcm_admission(cursor, request)
    if pcm_sample_rate_hz is not None and (
        type(pcm_sample_rate_hz) is not int or pcm_sample_rate_hz != pcm.sample_rate_hz
    ):
        raise RealtimePcmFormatError("stream input sample rate differs from its admission")
    if required_stage_role is not None and required_stage_role != pcm.stage_role:
        raise InvalidExecutionRequestError("this stream requires another admitted stage role")
    if validate_request is not None:
        validate_request(request)
    claimed_at = clock()
    verify_submit_eligibility(current.identity, facts, now=claimed_at)
    cursor.execute(_INSERT_CLAIM, (opening.submit_intent_id, to_unix_micros(claimed_at)))
    return RealtimeStreamClaim(request, claimed_at, pcm, opening)


def claim_realtime_tts_stream_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
    pcm_sample_rate_hz: int,
    input_credit_codepoints: int,
    max_message_bytes: int,
    gateway_policy_digest: str,
    validate_request: Callable[[SubmitRequest], None] | None = None,
) -> RealtimeTtsClaim:
    """Claim an original TTS text input and grant bounded PCM output."""
    current = _lock_realtime_submit(
        cursor,
        opening,
        gateway_id=gateway_id,
        host_node_id=host_node_id,
        pool_id=TTS_REALTIME_POOL_ID,
    )
    _ensure_claimable(current)
    request, pin, facts = _read_realtime_authority(cursor, opening, current)
    if _claim_exists(cursor, opening.submit_intent_id):
        raise SubmitIntentConflictError("the original realtime submit already owns a stream")
    profile = read_realtime_tts_profile(cursor, request.identity, pin)
    if profile.gateway_policy_digest != gateway_policy_digest:
        raise InvalidExecutionRequestError("configured realtime TTS policy differs from admission")
    if type(pcm_sample_rate_hz) is not int or pcm_sample_rate_hz != profile.sample_rate_hz:
        raise RealtimePcmFormatError("stream output sample rate differs from its admission")
    if (
        type(input_credit_codepoints) is not int
        or input_credit_codepoints < 1
        or type(max_message_bytes) is not int
        or not 1024 <= max_message_bytes <= 1_048_576
    ):
        raise InvalidExecutionRequestError("invalid realtime TTS stream limits")
    if validate_request is not None:
        validate_request(request)
    claimed_at = clock()
    verify_submit_eligibility(current.identity, facts, now=claimed_at)
    cursor.execute(_INSERT_CLAIM, (opening.submit_intent_id, to_unix_micros(claimed_at)))
    return RealtimeTtsClaim(
        request=request,
        opening=opening,
        claimed_at=claimed_at,
        profile=profile,
        input_credit_codepoints=min(input_credit_codepoints, profile.input_credit_codepoints),
        output_credit_samples=profile.output_credit_samples,
        max_message_bytes=min(max_message_bytes, profile.max_message_bytes),
    )


def lock_realtime_tts_stream_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeTtsClaim,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
    completing_delivery: bool = False,
) -> SubmissionIntent:
    """Revalidate TTS ownership and media authority before a short write."""
    current = _lock_realtime_submit(
        cursor,
        opening,
        gateway_id=gateway_id,
        host_node_id=host_node_id,
        pool_id=TTS_REALTIME_POOL_ID,
    )
    if completing_delivery:
        request, pin, mode = _read_stream_pin_and_close(cursor, opening, current)
        if mode == "abort":
            raise GatewayBarrierFencedError("the durable closure forbids completed TTS delivery")
        identity = current.identity
        verify_result_eligibility(
            identity,
            _read_lease_facts(cursor, identity.lease_id),
            sealed_min_fencing_token=_read_sealed_min_fencing_token(cursor, identity),
            now=clock(),
        )
    else:
        request, pin, facts = _read_realtime_authority(cursor, opening, current)
        verify_submit_eligibility(current.identity, facts, now=clock())
    _ensure_active(current)
    _check_claim(cursor, opening, claim.opening, request, claim.request)
    if read_realtime_tts_profile(cursor, request.identity, pin) != claim.profile:
        raise StaleSubmissionVersionError("the original realtime TTS admission changed")
    return current


def check_realtime_stream_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeStreamClaim,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
) -> None:
    """Revalidate claimed media work against the current fences without writing facts."""
    current, facts = lock_realtime_stream_in_transaction(
        cursor, opening, claim, gateway_id=gateway_id, host_node_id=host_node_id
    )
    verify_submit_eligibility(current.identity, facts, now=clock())


def lock_realtime_stream_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeStreamClaim,
    *,
    gateway_id: str,
    host_node_id: str,
) -> tuple[SubmissionIntent, LeaseFacts]:
    """Keep the original authority locked for a fresh admission check and short write."""
    current = _lock_realtime_submit(
        cursor, opening, gateway_id=gateway_id, host_node_id=host_node_id
    )
    request, _, facts = _read_realtime_authority(cursor, opening, current)
    _ensure_active(current)
    _verify_claim(cursor, opening, claim, request)
    return current, facts


def _ensure_active(current: SubmissionIntent) -> None:
    if (
        current.execution_state not in (ExecutionState.SUBMITTING, ExecutionState.EXECUTING)
        or current.cleanup_state is not CleanupState.PENDING
    ):
        raise ExecutionCleanupPendingError("the original realtime submit is no longer active")


def lock_realtime_asr_final_in_transaction(
    cursor: SubmitCursor,
    opening: RealtimeStreamIdentity,
    claim: RealtimeStreamClaim,
    *,
    gateway_id: str,
    host_node_id: str,
    clock: Callable[[], datetime],
    draining: bool,
) -> tuple[SubmissionIntent, bool]:
    """Lock publication authority for a caller that will verify the exact terminal."""
    current = _lock_realtime_submit(
        cursor, opening, gateway_id=gateway_id, host_node_id=host_node_id
    )
    request, _, mode = _read_stream_pin_and_close(cursor, opening, current)
    if mode == "abort" or (draining and mode != "drain"):
        raise GatewayBarrierFencedError("the durable closure does not permit ASR final delivery")
    _verify_claim(cursor, opening, claim, request)
    if claim.pcm.stage_role != "asr_review":
        raise InvalidExecutionRequestError("ASR final delivery requires the original review stage")

    live = (
        current.execution_state is ExecutionState.EXECUTING
        and current.cleanup_state is CleanupState.PENDING
    )
    settled = (
        mode == "drain"
        and current.execution_state is ExecutionState.SUCCEEDED
        and current.cleanup_state is CleanupState.COMPLETE
        and current.stop_evidence_kind is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
    )
    if not (live or settled):
        raise ExecutionCleanupPendingError("the original realtime ASR cannot deliver a final")
    identity = current.identity
    facts = _read_lease_facts(cursor, identity.lease_id)
    floor = _read_sealed_min_fencing_token(cursor, identity)
    at = clock()
    if mode == "drain":
        verify_result_eligibility(
            identity, facts, sealed_min_fencing_token=floor, now=at, allow_released=settled
        )
    else:
        verify_submit_identity(identity, facts, sealed_min_fencing_token=floor)
        verify_submit_eligibility(identity, facts, now=at)
    return current, mode == "drain"
