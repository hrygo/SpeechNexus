"""Immutable cancellation fence and keyed receipts for the original duplex TTS stage."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeSession,
    RealtimeTtsCancellation,
    SessionConflictError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection

_INSERT_FENCE = (
    "INSERT INTO speech_realtime_tts_cancellations "
    "(deployment_id, session_id, connection_id, stream_epoch, operation_id, attempt_id, "
    "lease_id, workspace_id, requested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_INSERT_RECEIPT = (
    "INSERT INTO speech_realtime_tts_cancellation_receipts "
    "(deployment_id, workspace_id, key_digest, session_id, accepted, result_status, "
    "result_cleanup_state, requested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
)


def _insert_target(statement: str) -> tuple[str, tuple[str, ...]]:
    """Derive the grant target and column order from a static INSERT declaration."""
    _, _, table, fields_and_values = statement.split(maxsplit=3)
    fields, _ = fields_and_values.split(") VALUES (", maxsplit=1)
    return table, tuple(field.strip() for field in fields.removeprefix("(").split(","))


TTS_CANCELLATIONS, TTS_CANCELLATION_COLUMNS = _insert_target(_INSERT_FENCE)
TTS_CANCELLATION_RECEIPTS, TTS_CANCELLATION_RECEIPT_COLUMNS = _insert_target(_INSERT_RECEIPT)
TTS_CANCELLATION_PIN_COLUMNS = tuple(
    name for name in TTS_CANCELLATION_COLUMNS if name != "requested_at"
)
_PIN_COLUMNS = ("connection_id", "stream_epoch", "operation_id", "attempt_id")


@dataclass(frozen=True, slots=True)
class TtsCancellationFence:
    lease_id: str
    requested_at: datetime


def find_tts_cancellation(
    connection: SpeechConnection, session: RealtimeSession, pin: dict[str, Any]
) -> TtsCancellationFence | None:
    row = connection.execute(
        "SELECT connection_id, stream_epoch, operation_id, attempt_id, "
        "lease_id, workspace_id, requested_at FROM speech_realtime_tts_cancellations "
        "WHERE deployment_id = ? AND session_id = ?",
        (session.deployment_id, session.session_id),
    ).fetchone()
    if row is None:
        return None
    if (
        not session.plan.supports_public_duplex
        or row["workspace_id"] != session.workspace_id
        or any(row[name] != pin[name] for name in _PIN_COLUMNS)
        or row["requested_at"] < pin["admitted_at"]
    ):
        raise SessionUnavailableError
    return TtsCancellationFence(row["lease_id"], row["requested_at"])


def record_tts_cancellation(
    connection: SpeechConnection,
    session: RealtimeSession,
    pin: dict[str, Any],
    fence: TtsCancellationFence,
) -> None:
    if fence.requested_at < pin["admitted_at"]:
        raise SessionUnavailableError
    values = {
        "deployment_id": session.deployment_id,
        "session_id": session.session_id,
        **{name: pin[name] for name in _PIN_COLUMNS},
        "lease_id": fence.lease_id,
        "workspace_id": session.workspace_id,
        "requested_at": fence.requested_at,
    }
    updated = connection.execute(
        _INSERT_FENCE,
        tuple(values[name] for name in TTS_CANCELLATION_COLUMNS),
    )
    if updated.rowcount != 1:
        raise SessionUnavailableError


def find_tts_cancellation_receipt(
    connection: SpeechConnection,
    session: RealtimeSession,
    operation_id: str,
    key_digest: str,
) -> RealtimeTtsCancellation | None:
    row = connection.execute(
        "SELECT session_id, accepted, result_status, result_cleanup_state, requested_at "
        "FROM speech_realtime_tts_cancellation_receipts "
        "WHERE deployment_id = ? AND workspace_id = ? AND key_digest = ?",
        (session.deployment_id, session.workspace_id, key_digest),
    ).fetchone()
    if row is None:
        return None
    if row["session_id"] != session.session_id:
        raise SessionConflictError
    return RealtimeTtsCancellation(
        operation_id,
        row["accepted"],
        row["result_status"],
        row["result_cleanup_state"],
        row["requested_at"],
    )


def record_tts_cancellation_receipt(
    connection: SpeechConnection,
    session: RealtimeSession,
    key_digest: str,
    receipt: RealtimeTtsCancellation,
) -> None:
    values = {
        "deployment_id": session.deployment_id,
        "workspace_id": session.workspace_id,
        "key_digest": key_digest,
        "session_id": session.session_id,
        "accepted": receipt.accepted,
        "result_status": receipt.status,
        "result_cleanup_state": receipt.cleanup_state,
        "requested_at": receipt.requested_at,
    }
    connection.execute(
        _INSERT_RECEIPT,
        tuple(values[name] for name in TTS_CANCELLATION_RECEIPT_COLUMNS),
    )
