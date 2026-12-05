"""Read backend-owned cancellation fences inside the submit transaction.

The fence row is keyed by the execution operation identity. For a public Job the
backend uses the Job identity as that operation identity, so the gateway can find
the durable acceptance fact without a second database or a new request field.

Taking the canonical Job row lock (``coordination_jobs``, ``FOR UPDATE``) before
reading the fence orders concatenated submit and acceptance transactions: the
acceptance writer holds that same row while it writes the fence, so either the
submit commits before acceptance, or the submit waits and then observes the
committed fence and refuses to create an execution. The lock is the portable
replacement for the transaction-scoped advisory key this module used to take; the
gateway holds only the row-lock allowance (``UPDATE (claim_version)``), never a
write.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from speechnexus_contracts.cancellation_fence import JOB_CANCELLATION_FENCE_TABLE
from speechnexus_contracts.execution import parse

from speechnexus_gateway.domain.canonical import JsonValue, command_digest
from speechnexus_gateway.domain.realtime_stream import (
    TTS_REALTIME_POOL_ID,
    RealtimeTtsAdmission,
    RealtimeTtsQualificationText,
    realtime_submit_stream,
)
from speechnexus_gateway.domain.submission import (
    InvalidExecutionRequestError,
    SubmissionIdentity,
    SubmissionStoreError,
    SubmitRequest,
)
from speechnexus_portable_sql.realtime_fence import QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX

if TYPE_CHECKING:
    from speechnexus_gateway.infrastructure.submit_sql import SubmitCursor

_SELECT_REALTIME_PIN = (
    "SELECT p.deployment_id, p.session_id, p.connection_id, p.stream_epoch "
    "FROM speech_realtime_session_connections AS p "
    "JOIN admission_attempts AS a "
    "ON a.operation_id = p.operation_id AND a.attempt_id = p.attempt_id "
    "AND a.request_digest = p.admission_request_digest "
    "WHERE p.operation_id = ? AND p.attempt_id = ?"
)
_SELECT_REALTIME_CLOSE = (
    "SELECT close_mode FROM speech_realtime_session_closures "
    "WHERE deployment_id = ? AND session_id = ?"
)
_SELECT_REALTIME_TTS_CANCELLATION = (
    "SELECT 1 FROM speech_realtime_tts_cancellations AS c "
    "WHERE (c.deployment_id, c.session_id, c.connection_id, c.stream_epoch, c.operation_id, "
    "c.attempt_id, c.lease_id, c.workspace_id) = (?, ?, ?, ?, ?, ?, ?, ?)"
)
_REALTIME_TTS_PROFILE_COLUMNS = (
    "SELECT sample_rate_hz, max_output_audio_ms, max_message_bytes, max_session_duration_ms, "
    "input_credit_codepoints, output_credit_samples, voice_revision_id, gateway_policy_digest, "
    "command_digest"
)
_SELECT_REALTIME_TTS_PROFILE = (
    _REALTIME_TTS_PROFILE_COLUMNS + " FROM gateway_realtime_tts_profiles WHERE lease_id = ?"
)
_SELECT_REALTIME_TTS_QUALIFICATION_PROFILE = (
    _REALTIME_TTS_PROFILE_COLUMNS + ", text_event_digests, terminal_text_kind "
    "FROM gateway_realtime_tts_qualification_profiles WHERE lease_id = ?"
)


@dataclass(frozen=True, slots=True)
class RealtimeSubmitPin:
    deployment_id: str
    session_id: str
    stream_id: str
    stream_epoch: int


def cancellation_fence_present(cursor: SubmitCursor, operation_id: str) -> bool:
    """Lock the Job row and read the fence; a missing row means no accepted cancellation."""
    cursor.execute(
        "SELECT job_id FROM coordination_jobs WHERE job_id = ? FOR UPDATE", (operation_id,)
    )
    cursor.execute(
        f"SELECT job_id FROM {JOB_CANCELLATION_FENCE_TABLE} WHERE job_id = ?",
        (operation_id,),
    )
    return bool(cursor.fetchall())


def has_realtime_submit_pin(cursor: SubmitCursor, identity: SubmissionIdentity) -> bool:
    """Detect connection ownership before validating any candidate command."""
    cursor.execute(
        "SELECT operation_id FROM speech_realtime_session_connections "
        "WHERE operation_id = ? AND attempt_id = ?",
        (identity.operation_id, identity.attempt_id),
    )
    return bool(cursor.fetchall())


def read_realtime_submit_pin(
    cursor: SubmitCursor,
    identity: SubmissionIdentity,
    request_document: str,
    *,
    expected_stream: tuple[str, int] | None = None,
) -> RealtimeSubmitPin:
    """Verify the admitted connection and frozen command under the caller's attempt lock."""
    cursor.execute(_SELECT_REALTIME_PIN, (identity.operation_id, identity.attempt_id))
    pins = cursor.fetchall()
    if len(pins) != 1:
        raise SubmissionStoreError("the original realtime connection is unavailable")
    pin = pins[0]
    if (
        not all(
            isinstance(pin.get(field), str) and pin[field]
            for field in ("deployment_id", "session_id", "connection_id")
        )
        or type(pin.get("stream_epoch")) is not int
        or pin["stream_epoch"] < 1
    ):
        raise SubmissionStoreError("the original realtime connection is unverifiable")

    try:
        value = json.loads(request_document)
        command = parse("SubmitExecutionRequest", value["execution_request"])["command"]
        request = SubmitRequest(identity, cast(JsonValue, command), value["output_stream_id"])
        stream = pin["connection_id"], pin["stream_epoch"]
        if (
            request.request_document != request_document
            or command_digest(request.command) != identity.command_digest
            or realtime_submit_stream(request) != stream
            or (expected_stream is not None and expected_stream != stream)
        ):
            raise ValueError
    except KeyError, OverflowError, RecursionError, TypeError, ValueError:
        raise InvalidExecutionRequestError(
            "submit does not match the original realtime stream"
        ) from None
    return RealtimeSubmitPin(
        pin["deployment_id"], pin["session_id"], pin["connection_id"], pin["stream_epoch"]
    )


def read_realtime_tts_profile(
    cursor: SubmitCursor, identity: SubmissionIdentity, pin: RealtimeSubmitPin
) -> RealtimeTtsAdmission:
    """Verify the command and output policy against the already pinned admission."""
    qualification = pin.deployment_id.startswith(QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX)
    cursor.execute(
        _SELECT_REALTIME_TTS_QUALIFICATION_PROFILE
        if qualification
        else _SELECT_REALTIME_TTS_PROFILE,
        (identity.lease_id,),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise SubmissionStoreError("the original realtime TTS admission is unavailable")
    try:
        row = rows[0]
        if qualification:
            digests = row.pop("text_event_digests")
            if not isinstance(digests, list) or len(digests) != 2:
                raise ValueError
            row["qualification_text"] = RealtimeTtsQualificationText(
                digests[0], digests[1], row.pop("terminal_text_kind")
            )
        profile = RealtimeTtsAdmission(**row)
    except KeyError, TypeError, ValueError, OverflowError:
        raise SubmissionStoreError("the original realtime TTS admission is unverifiable") from None
    if (
        identity.pool_id != TTS_REALTIME_POOL_ID
        or identity.voice_revision_id != profile.voice_revision_id
        or identity.command_digest != profile.command_digest
        or identity.max_output_audio_ms != profile.max_output_audio_ms
        or identity.sample_rate_hz != profile.sample_rate_hz
    ):
        raise InvalidExecutionRequestError("submit does not match the original realtime TTS policy")
    return profile


def read_realtime_close_mode(
    cursor: SubmitCursor, pin: RealtimeSubmitPin
) -> Literal["drain", "abort"] | None:
    """Read the durable session closure while its original attempt lock is held."""
    cursor.execute(_SELECT_REALTIME_CLOSE, (pin.deployment_id, pin.session_id))
    closures = cursor.fetchall()
    if not closures:
        return None
    if len(closures) != 1:
        raise SubmissionStoreError("the realtime closure is unverifiable")
    mode = closures[0].get("close_mode")
    if mode not in ("drain", "abort"):
        raise SubmissionStoreError("the realtime closure is unverifiable")
    return cast(Literal["drain", "abort"], mode)


def read_realtime_tts_cancellation(
    cursor: SubmitCursor, pin: RealtimeSubmitPin, identity: SubmissionIdentity
) -> bool:
    """Read the exact TTS lane fence under the original attempt lock."""
    if identity.pool_id != TTS_REALTIME_POOL_ID:
        return False
    cursor.execute(
        _SELECT_REALTIME_TTS_CANCELLATION,
        (
            pin.deployment_id,
            pin.session_id,
            pin.stream_id,
            pin.stream_epoch,
            identity.operation_id,
            identity.attempt_id,
            identity.lease_id,
            identity.workspace_id,
        ),
    )
    return bool(cursor.fetchall())


def realtime_cancellation_fence_present(
    cursor: SubmitCursor,
    identity: SubmissionIdentity,
    request_document: str,
    *,
    expected_stream: tuple[str, int] | None = None,
) -> bool:
    """Verify the exact stream before reading closure under the caller's attempt lock."""
    pin = read_realtime_submit_pin(
        cursor, identity, request_document, expected_stream=expected_stream
    )
    if identity.pool_id == TTS_REALTIME_POOL_ID:
        read_realtime_tts_profile(cursor, identity, pin)
    return (
        read_realtime_tts_cancellation(cursor, pin, identity)
        or read_realtime_close_mode(cursor, pin) is not None
    )


__all__ = [
    "cancellation_fence_present",
    "has_realtime_submit_pin",
    "read_realtime_close_mode",
    "read_realtime_submit_pin",
    "read_realtime_tts_cancellation",
    "read_realtime_tts_profile",
    "realtime_cancellation_fence_present",
]
