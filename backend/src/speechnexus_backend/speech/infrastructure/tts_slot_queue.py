"""Durable FIFO ordering for one TTS resource pool."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import cast

from speechnexus_backend.speech.application.speech_synthesis import SpeechUnavailableError
from speechnexus_backend.speech.domain.admission import AdmissionRejectedError, AdmitRecipe
from speechnexus_backend.speech.domain.runtime_intents import digest, identifier, integer
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import AdmissionCursor
from speechnexus_backend.speech.infrastructure.leases_postgres import (
    _BudgetExpiredError,
    _DeadlineCursor,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection, SpeechPool
from speechnexus_backend.speech.infrastructure.transcription_submit import command_digest
from speechnexus_portable_sql.transaction import insert_if_absent
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

TTS_SLOT_WAITERS = "tts_slot_waiters"
ELIGIBLE_TTS_SLOT_WAITERS = "tts_slot_eligible_waiters"
TTS_SLOT_FILE_COLUMNS = ("operation_id", "pool_id", "intent_digest", "deadline_at_us")
TTS_SLOT_REALTIME_COLUMNS = ("realtime_deployment_id", "realtime_session_id")
TTS_SLOT_SELECT_COLUMNS = (*TTS_SLOT_FILE_COLUMNS, *TTS_SLOT_REALTIME_COLUMNS, "queue_order")
TTS_SLOT_ELIGIBLE_COLUMNS = ("pool_id", "operation_id", "deadline_at_us", "queue_order")


class SpeechSlotWaitingError(SpeechUnavailableError):
    """A confirmed FIFO or capacity refusal for a still-pending original request."""


def require_tts_slot_queue(connection: SpeechConnection) -> None:
    """Verify the shared queue uses the migrated schema and writer grants."""
    try:
        connection.execute(
            "SELECT queue_order,realtime_deployment_id,realtime_session_id "
            "FROM tts_slot_waiters WHERE FALSE"
        )
        connection.execute(
            "SELECT operation_id,pool_id,deadline_at_us,queue_order "
            "FROM tts_slot_eligible_waiters WHERE FALSE"
        )
        connection.execute(
            "INSERT INTO tts_slot_waiters (operation_id,pool_id,intent_digest,deadline_at_us) "
            "SELECT operation_id,pool_id,intent_digest,deadline_at_us "
            "FROM tts_slot_waiters WHERE FALSE"
        )
    except psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege:
        raise ValueError(
            "Shared TTS slot requires alembic upgrade head and API role grant replay"
        ) from None


@dataclass(frozen=True, slots=True)
class TtsSlotTicket:
    operation_id: str
    pool_id: str
    intent_digest: str
    deadline_at_us: int
    realtime_session: tuple[str, str] | None = None

    def __post_init__(self) -> None:
        identifier(self.operation_id)
        identifier(self.pool_id)
        digest(self.intent_digest)
        integer(self.deadline_at_us, minimum=1)
        if self.realtime_session is not None:
            for value in self.realtime_session:
                identifier(value)


def build_tts_slot_ticket(
    command: AdmitRecipe, *, realtime_session: tuple[str, str] | None = None
) -> TtsSlotTicket:
    request = command.request
    if len(request.stages) != 1 or request.stages[0].reserved_slots != 1:
        raise AdmissionRejectedError("recipe_mismatch")
    stage = asdict(request.stages[0])
    del stage["expected_instance_version"]
    body = json.loads(command.business_command.document)
    if realtime_session is None:
        del body["gateway_request"]["deadline_at"]
    intent_digest = command_digest(
        {
            "body": body,
            "stage": stage,
            "authority": asdict(request.authorities[0]),
            "manifest_id": request.manifest_id,
            "recipe_digest": request.recipe_digest,
        }
    )
    return TtsSlotTicket(
        request.identity.operation_id,
        request.stages[0].pool_id,
        intent_digest,
        request.deadline_at_us,
        realtime_session,
    )


class PostgresTtsSlotQueue:
    def __init__(self, pool: SpeechPool, *, timeout_seconds: float = 3) -> None:
        if not 0 < timeout_seconds <= 30:
            raise ValueError("TTS slot queue requires a bounded transaction deadline")
        self._pool = pool
        self._timeout = timeout_seconds

    def enroll(self, ticket: TtsSlotTicket) -> int:
        """Serialize queue order on the same pool row the allocator locks."""
        deadline = time.monotonic() + self._timeout
        try:
            with (
                self._pool.connection(timeout=self._timeout) as connection,
                connection.cursor() as raw,
            ):
                cursor = _DeadlineCursor(cast(AdmissionCursor, raw), deadline)
                return enroll_tts_slot(cursor, ticket, clock=cursor.clock)
        except (
            AdmissionRejectedError,
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            _BudgetExpiredError,
            psycopg.Error,
        ):
            raise SpeechUnavailableError("TTS slot enrollment is unavailable") from None


def enroll_tts_slot(
    cursor: AdmissionCursor, ticket: TtsSlotTicket, *, clock: Callable[[], int]
) -> int:
    """The outer transaction owns the pool lock, ticket and any following admission."""
    cursor.execute(
        "SELECT pool_id FROM resource_pools WHERE pool_id=? FOR UPDATE", (ticket.pool_id,)
    )
    if len(cursor.fetchall()) != 1 or clock() >= ticket.deadline_at_us:
        raise AdmissionRejectedError("lease_not_active")
    original = _read_ticket(cursor, ticket)
    if original is None:
        params = (ticket.operation_id, ticket.pool_id, ticket.intent_digest, ticket.deadline_at_us)
        if ticket.realtime_session is None:
            insert_if_absent(
                cursor,
                "INSERT INTO tts_slot_waiters "
                "(operation_id,pool_id,intent_digest,deadline_at_us) VALUES (?,?,?,?)",
                params,
            )
        else:
            insert_if_absent(
                cursor,
                "INSERT INTO tts_slot_waiters (operation_id,pool_id,intent_digest,deadline_at_us,"
                "realtime_deployment_id,realtime_session_id) VALUES (?,?,?,?,?,?)",
                (*params, *ticket.realtime_session),
            )
        original = _read_ticket(cursor, ticket)
    if original is None or clock() >= original[0]:
        raise AdmissionRejectedError("lease_not_active")
    return original[0]


def _read_ticket(cursor: AdmissionCursor, ticket: TtsSlotTicket) -> tuple[int, int] | None:
    cursor.execute(
        "SELECT pool_id,intent_digest,deadline_at_us,queue_order,"
        "realtime_deployment_id,realtime_session_id "
        "FROM tts_slot_waiters WHERE operation_id=?",
        (ticket.operation_id,),
    )
    rows = cursor.fetchall()
    if not rows:
        return None
    if (
        len(rows) != 1
        or any(rows[0][name] != getattr(ticket, name) for name in ("pool_id", "intent_digest"))
        or tuple(rows[0][name] for name in TTS_SLOT_REALTIME_COLUMNS)
        != (ticket.realtime_session or (None, None))
    ):
        raise AdmissionRejectedError("idempotency_conflict")
    return cast(int, rows[0]["deadline_at_us"]), cast(int, rows[0]["queue_order"])


def realtime_tts_slot_owner(connection: SpeechConnection, session: tuple[str, str]) -> str | None:
    row = connection.execute(
        "SELECT operation_id FROM tts_slot_waiters "
        "WHERE realtime_deployment_id=? AND realtime_session_id=?",
        session,
    ).fetchone()
    return None if row is None else cast(str, row["operation_id"])


def require_tts_slot_turn(
    cursor: AdmissionCursor, ticket: TtsSlotTicket, *, clock: Callable[[], int]
) -> None:
    """Check the original waiter while the admission transaction holds the pool row."""
    original = _read_ticket(cursor, ticket)
    now = clock()
    if original is None or original[0] != ticket.deadline_at_us or now >= ticket.deadline_at_us:
        raise AdmissionRejectedError("lease_not_active")
    cursor.execute(
        "SELECT min(queue_order) AS first_order, "
        "max(CASE WHEN operation_id=? THEN 1 ELSE 0 END) AS present "
        "FROM tts_slot_eligible_waiters WHERE pool_id=? AND deadline_at_us>?",
        (ticket.operation_id, ticket.pool_id, now),
    )
    first = cursor.fetchall()
    if len(first) != 1 or first[0]["present"] != 1:
        raise AdmissionRejectedError("lease_not_active")
    if first[0]["first_order"] != original[1]:
        raise AdmissionRejectedError("capacity_exhausted")
