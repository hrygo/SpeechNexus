"""PostgreSQL authority for realtime sessions and their original admission."""

from __future__ import annotations

import json
import uuid
from abc import abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, Protocol

from speechnexus_contracts.execution_models import SubmitExecutionRequest

from speechnexus_backend.speech.application.leases import LeaseTransactions
from speechnexus_backend.speech.domain.admission import (
    AdmissionIdentity,
    AdmissionRejectedError,
    AdmissionRequest,
    AdmissionResult,
    AdmitRecipe,
)
from speechnexus_backend.speech.domain.owners import REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import (
    DEFERRED_TTS_SESSION_PREFIX,
    REALTIME_DUPLEX_OPERATION_KINDS,
    REALTIME_DUPLEX_TASK_KIND,
    REALTIME_INITIAL_STREAM_EPOCH,
    CancelMode,
    RealtimeAbortTarget,
    RealtimeConnectionAdmission,
    RealtimeOperation,
    RealtimeSession,
    RealtimeStreamHandoff,
    RealtimeTtsCancellation,
    RealtimeTtsSlotWaitingError,
    SessionConflictError,
    SessionCreateIntent,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionPlan,
    SessionRejectedError,
    SessionUnavailableError,
    deferred_tts_connection_id,
    realtime_duplex_operation_suffix,
)
from speechnexus_backend.speech.domain.runtime_intents import digest, identifier
from speechnexus_backend.speech.infrastructure.admission_codec import (
    PreparedAdmission,
    business_command_from_value,
    prepare_admission,
)
from speechnexus_backend.speech.infrastructure.admission_recovery_sql import (
    read_original_with_request,
)
from speechnexus_backend.speech.infrastructure.admission_sql import (
    INITIAL_ADMISSION_VERSION,
    admit_in_transaction,
)
from speechnexus_backend.speech.infrastructure.binding_disable_barrier import (
    lock_binding,
    revision_is_disabled,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection, SpeechPool
from speechnexus_backend.speech.infrastructure.realtime_admission_recipe import (
    realtime_admission_identity,
    realtime_binding_revisions,
    realtime_component_plan,
    realtime_connection_command,
    realtime_submit_pins,
)
from speechnexus_backend.speech.infrastructure.realtime_deferred_tts_sql import (
    DeferredTts,
    read_deferred_tts,
    record_deferred_tts,
)
from speechnexus_backend.speech.infrastructure.realtime_operation_sql import project_operations
from speechnexus_backend.speech.infrastructure.realtime_session_closure_sql import (
    CloseSource,
    closure_candidates,
    find_closure,
    mark_settled,
    project_closure,
    read_abort_targets,
    read_closure_leases,
    request_closure,
)
from speechnexus_backend.speech.infrastructure.realtime_stream_handoff import build_stream_handoff
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests
from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TtsCancellationFence,
    find_tts_cancellation,
    find_tts_cancellation_receipt,
    record_tts_cancellation,
    record_tts_cancellation_receipt,
)
from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
    build_tts_slot_ticket,
    enroll_tts_slot,
    realtime_tts_slot_owner,
    require_tts_slot_turn,
)
from speechnexus_portable_sql.clock import now_us, to_epoch_us
from speechnexus_portable_sql.keyed_lock import (
    COORDINATION_KEYED_LOCK_TABLE,
    acquire_in,
    binding_lock_key,
    bucket_for_key,
)
from speechnexus_portable_sql.realtime_fence import (
    LOCK_ADMISSION_ATTEMPT,
    QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX,
)
from speechnexus_portable_sql.vendor import Jsonb, PoolClosed, PoolTimeout, TooManyRequests, psycopg

type SpeechCursor = psycopg.Cursor[dict[str, Any]]
type _Operation = Literal["create", "cancel"]
type _KeyedOperation = _Operation | Literal["cancel-operation"]
type PrepareConnection = Callable[[SpeechCursor, RealtimeSession, str], AdmitRecipe]


class RealtimeQualificationProbe(Protocol):
    """Bind private session writes to one independently authorized probe."""

    @property
    def deployment_id(self) -> str: ...
    @property
    def workspace_id(self) -> str: ...
    @property
    def session_id(self) -> str: ...
    @property
    def connection_id(self) -> str: ...
    @property
    def create_key_digest(self) -> str: ...

    @abstractmethod
    def verify_replay(
        self, cursor: SpeechCursor, identity: AdmissionIdentity, request_digest: str
    ) -> None:
        """Match the durable receipt without reauthorizing the admitted execution."""

    @abstractmethod
    def record_admission(
        self,
        cursor: SpeechCursor,
        session: RealtimeSession,
        prepared: PreparedAdmission,
        *,
        clock: Callable[[], int],
    ) -> None:
        """Recheck the live authorization and write its receipt on this transaction."""


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

SESSION_CREATE_COLUMNS = (
    "deployment_id",
    "workspace_id",
    "session_id",
    "created_at",
    "expires_at",
    "request",
    "effective_configuration",
    "limits",
    "command",
)
_SESSION_COLUMNS = ", ".join(
    ("closed_at", *(column for column in SESSION_CREATE_COLUMNS if column != "request"))
)
SESSION_RECEIPT_COLUMNS = (
    "deployment_id",
    "workspace_id",
    "operation",
    "key_digest",
    "request_digest",
    "session_id",
    "result_status",
    "result_closed_at",
)
SESSION_CONNECTION_COLUMNS = (
    "deployment_id",
    "session_id",
    "connection_id",
    "stream_epoch",
    "operation_id",
    "attempt_id",
    "admission_request_digest",
    "admitted_at",
)


def _insert_statement(table: str, columns: tuple[str, ...]) -> str:
    # The caller supplies only schema declarations also used by the column grants.
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    return "INSERT INTO " + table + " (" + names + ") VALUES (" + marks + ")"


_INSERT_SESSION = _insert_statement("speech_realtime_sessions", SESSION_CREATE_COLUMNS)
_INSERT_RECEIPT = _insert_statement("speech_realtime_session_receipts", SESSION_RECEIPT_COLUMNS)
_INSERT_CONNECTION = _insert_statement(
    "speech_realtime_session_connections", SESSION_CONNECTION_COLUMNS
)


@dataclass(frozen=True, slots=True)
class _OriginalConnection:
    receipt: RealtimeConnectionAdmission
    request: AdmissionRequest = field(repr=False)
    stage_roles: object = field(repr=False)
    submit_commands: object = field(repr=False)


class PostgresRealtimeSessions:
    def __init__(
        self,
        pool: SpeechPool,
        resolve: Callable[[SpeechCursor, SessionCreateIntent], SessionPlan] | None = None,
        *,
        check_workspace: Callable[[SpeechCursor, str], None] | None = None,
        timeout_seconds: float = 3,
        clock: Callable[[], datetime] | None = None,
        prepare_connection: PrepareConnection | None = None,
        max_command_bytes: int = 65_536,
        qualification_probe: RealtimeQualificationProbe | None = None,
        shared_tts_slot: bool = False,
        read_pool: SpeechPool | None = None,
    ) -> None:
        if isinstance(timeout_seconds, bool) or not 0 < timeout_seconds <= 30:
            raise ValueError("Realtime session transactions require a bounded timeout")
        if type(max_command_bytes) is not int or not 1024 <= max_command_bytes <= 1_048_576:
            raise ValueError("Realtime admission requires a bounded command limit")
        if qualification_probe is not None:
            if not qualification_probe.deployment_id.startswith(
                QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX
            ):
                raise ValueError("Realtime qualification requires a private deployment")
            for value in (
                qualification_probe.deployment_id,
                qualification_probe.workspace_id,
                qualification_probe.session_id,
                qualification_probe.connection_id,
            ):
                identifier(value)
            digest(qualification_probe.create_key_digest)
        self._pool = pool
        self._read_pool = read_pool
        self._resolve = resolve
        self._check_workspace = check_workspace
        self._timeout = timeout_seconds
        self._clock = clock
        self._prepare_connection = prepare_connection
        self._max_command_bytes = max_command_bytes
        self._qualification_probe = qualification_probe
        self._shared_tts_slot = shared_tts_slot

    def _require_scope(
        self,
        deployment_id: str,
        *,
        session_id: str | None = None,
        connection_id: str | None = None,
        admission: bool = False,
    ) -> RealtimeQualificationProbe | None:
        probe = self._qualification_probe
        if probe is None:
            if admission and deployment_id.startswith(QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX):
                raise SessionRejectedError("policy_or_resource_disabled")
        elif (
            deployment_id != probe.deployment_id
            or (session_id is not None and session_id != probe.session_id)
            or (connection_id is not None and connection_id != probe.connection_id)
        ):
            raise SessionRejectedError("policy_or_resource_disabled")
        return probe

    @contextmanager
    def _transaction(self, *, write: bool, snapshot: bool = False) -> Iterator[SpeechConnection]:
        active_pool = self._pool if (write or self._read_pool is None) else self._read_pool
        try:
            with active_pool.connection(timeout=self._timeout) as connection:
                if not write:
                    connection.execute(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                        if snapshot
                        else "SET TRANSACTION READ ONLY"
                    )
                connection.execute(
                    "SELECT set_config('statement_timeout', ?, true)",
                    (str(max(1, int(self._timeout * 1000))),),
                )
                yield connection
        except PoolClosed, PoolTimeout, TooManyRequests:
            raise SessionUnavailableError from None
        except psycopg.OperationalError, psycopg.InterfaceError, psycopg.errors.QueryCanceled:
            if write:
                raise SessionOutcomeUnknownError from None
            raise SessionUnavailableError from None
        except psycopg.Error:
            raise SessionUnavailableError from None

    def _now(self, connection: SpeechConnection) -> datetime:
        return _EPOCH + timedelta(microseconds=self._now_us(connection))

    def _now_us(self, connection: SpeechConnection) -> int:
        if self._clock is not None:
            return to_epoch_us(self._clock())
        return now_us(connection)

    def create(self, intent: SessionCreateIntent) -> RealtimeSession:
        probe = self._require_scope(intent.deployment_id, admission=True)
        if probe is not None and (
            intent.workspace_id != probe.workspace_id
            or intent.key_digest != probe.create_key_digest
        ):
            raise SessionRejectedError("policy_or_resource_disabled")
        resolve = self._resolve
        if resolve is None:
            raise SessionUnavailableError
        with self._transaction(write=True) as connection:
            if intent.key_digest is not None:
                _lock_key(
                    connection,
                    intent.deployment_id,
                    intent.workspace_id,
                    "create",
                    intent.key_digest,
                )
            with connection.cursor() as cursor:
                if self._check_workspace is not None:
                    self._check_workspace(cursor, intent.workspace_id)
                if intent.key_digest is not None:
                    receipt = _find_receipt(
                        connection,
                        intent.deployment_id,
                        intent.workspace_id,
                        "create",
                        intent.key_digest,
                        intent.request_digest,
                    )
                    if receipt is not None:
                        session = _find_session(
                            connection, intent.deployment_id, receipt["session_id"]
                        )
                        if probe is not None and (
                            session.session_id != probe.session_id
                            or session.workspace_id != probe.workspace_id
                        ):
                            raise SessionUnavailableError
                        return _replay_receipt(session, receipt)
                plan = resolve(cursor, intent)
                if probe is not None and not plan.supports_public_tts:
                    raise SessionRejectedError("recipe_mismatch")
                if self._shared_tts_slot and plan.supports_public_duplex:
                    plan = replace(plan, command={**plan.command, "deferred_tts": True})
            created_at = self._now(connection)
            session = RealtimeSession(
                session_id="sess_" + uuid.uuid4().hex if probe is None else probe.session_id,
                deployment_id=intent.deployment_id,
                workspace_id=intent.workspace_id,
                created_at=created_at,
                expires_at=created_at + timedelta(seconds=intent.expires_in_s),
                plan=plan,
                status="created",
            )
            connection.execute(
                _INSERT_SESSION,
                (
                    session.deployment_id,
                    session.workspace_id,
                    session.session_id,
                    session.created_at,
                    session.expires_at,
                    Jsonb(intent.request),
                    Jsonb(plan.effective_configuration),
                    Jsonb(plan.limits),
                    Jsonb(plan.command),
                ),
            )
            if intent.key_digest is not None:
                _record_receipt(
                    connection, session, "create", intent.key_digest, intent.request_digest
                )
            return session

    def get(self, deployment_id: str, session_id: str) -> RealtimeSession:
        self._require_scope(deployment_id, session_id=session_id)
        _require_public_session_id(session_id)
        with self._transaction(write=False, snapshot=True) as connection:
            session = _find_session(connection, deployment_id, session_id)
            pin = _find_connection(connection, session)
            if pin is not None:
                return self._project_connection(connection, session, pin)
            return _at_time(session, self._now(connection))

    def begin_duplex_tts(
        self,
        deployment_id: str,
        session_id: str,
        connection_id: str,
        command: dict[str, Any],
    ) -> RealtimeSession:
        """Freeze the original utterance and child authority before it enters the queue."""
        self._require_scope(deployment_id, session_id=session_id, connection_id=connection_id)
        start = business_command_from_value(command, max_command_bytes=self._max_command_bytes)
        with self._transaction(write=True) as connection:
            parent = _find_session(connection, deployment_id, session_id, lock=True)
            pin = _find_connection(connection, parent)
            if (
                not parent.plan.defers_duplex_tts
                or pin is None
                or pin["connection_id"] != connection_id
            ):
                raise SessionConflictError
            link = read_deferred_tts(connection, parent)
            if link is not None:
                if link.start_digest != start.request_digest:
                    raise SessionConflictError
                return _read_deferred_child(connection, parent, link)
            if find_closure(connection, parent) is not None:
                raise SessionRejectedError("realtime_session_closed")
            original = self._read_connection(
                connection, _deferred_parent_asr(parent), connection_id, pin
            )
            expires_at = _EPOCH + timedelta(microseconds=original.request.deadline_at_us)
            now = self._now(connection)
            if now >= expires_at:
                raise SessionRejectedError("realtime_session_expired")
            child = RealtimeSession(
                session_id=DEFERRED_TTS_SESSION_PREFIX + uuid.uuid4().hex,
                deployment_id=parent.deployment_id,
                workspace_id=parent.workspace_id,
                created_at=now,
                expires_at=expires_at,
                plan=realtime_component_plan(parent.plan, "tts"),
                status="created",
            )
            connection.execute(
                _INSERT_SESSION,
                (
                    child.deployment_id,
                    child.workspace_id,
                    child.session_id,
                    child.created_at,
                    child.expires_at,
                    Jsonb(command),
                    Jsonb(child.plan.effective_configuration),
                    Jsonb(child.plan.limits),
                    Jsonb(child.plan.command),
                ),
            )
            record_deferred_tts(
                connection, parent, DeferredTts(child.session_id, start.request_digest)
            )
            return child

    def finish_duplex_tts(self, deployment_id: str, session_id: str, connection_id: str) -> None:
        self._require_scope(deployment_id, session_id=session_id, connection_id=connection_id)
        with self._transaction(write=True) as connection:
            parent = _find_session(connection, deployment_id, session_id, lock=True)
            pin = _find_connection(connection, parent)
            if (
                not parent.plan.defers_duplex_tts
                or pin is None
                or pin["connection_id"] != connection_id
            ):
                raise SessionConflictError
            _close_deferred_tts(
                connection, parent, mode="drain", source="cancel", now=self._now(connection)
            )

    def get_operation(self, deployment_id: str, operation_id: str) -> RealtimeOperation:
        self._require_scope(deployment_id)
        identifier(deployment_id)
        identifier(operation_id)
        base, _, suffix = operation_id.rpartition("-")
        is_stage_id = suffix in REALTIME_DUPLEX_OPERATION_KINDS
        admission_operation_id = base if is_stage_id else operation_id
        with self._transaction(write=False, snapshot=True) as connection:
            session_id = _find_operation_session(connection, deployment_id, admission_operation_id)
            self._require_scope(deployment_id, session_id=session_id)
            _require_public_session_id(session_id)
            session = _find_session(connection, deployment_id, session_id)
            if session.plan.supports_public_duplex != is_stage_id:
                raise SessionNotFoundError
            pin = _find_connection(connection, session)
            if pin is None or pin["operation_id"] != admission_operation_id:
                raise SessionUnavailableError
            projection = self._project_connection(connection, session, pin)
            for operation in projection.public_operations:
                if operation.operation_id == operation_id:
                    return operation
            raise SessionNotFoundError

    def cancel_tts_operation(
        self,
        deployment_id: str,
        operation_id: str,
        key_digest: str | None,
        *,
        connection_id: str | None = None,
    ) -> RealtimeTtsCancellation:
        """Accept cancellation only for the admitted TTS lane of a duplex session."""
        self._require_scope(deployment_id, connection_id=connection_id)
        identifier(deployment_id)
        identifier(operation_id)
        if connection_id is not None:
            identifier(connection_id)
        original_id = operation_id.removesuffix(realtime_duplex_operation_suffix("tts"))
        if not original_id or original_id == operation_id:
            raise SessionNotFoundError

        with self._transaction(write=True) as connection:
            session_id = _find_operation_session(connection, deployment_id, original_id)
            self._require_scope(deployment_id, session_id=session_id)
            if key_digest is not None:
                hint = _find_session(connection, deployment_id, session_id)
                _lock_key(
                    connection, deployment_id, hint.workspace_id, "cancel-operation", key_digest
                )
            session = _find_session(connection, deployment_id, session_id, lock=True)
            if not session.plan.supports_public_duplex:
                raise SessionNotFoundError
            pin = _find_connection(connection, session)
            if pin is None or pin["operation_id"] != original_id:
                raise SessionUnavailableError
            if connection_id is not None and pin["connection_id"] != connection_id:
                raise SessionNotFoundError
            if session.plan.defers_duplex_tts:
                return self._cancel_deferred_operation(
                    connection, session, pin, operation_id, key_digest
                )
            if key_digest is not None:
                replay = find_tts_cancellation_receipt(
                    connection, session, operation_id, key_digest
                )
                if replay is not None:
                    if replay.accepted:
                        fence = find_tts_cancellation(connection, session, pin)
                        if fence is None or fence.requested_at != replay.requested_at:
                            raise SessionUnavailableError
                    return replay

            # Match full session closure: session first, then the lock shared by
            # Gateway submit/claim and lease release. No budget locks or external I/O follow.
            if (
                connection.execute(
                    LOCK_ADMISSION_ATTEMPT, (original_id, pin["attempt_id"])
                ).fetchone()
                is None
            ):
                raise SessionUnavailableError
            submits, admission = self._read_submits(connection, session, pin)
            fence = find_tts_cancellation(connection, session, pin)
            projection = project_operations(
                connection,
                project_closure(session, find_closure(connection, session)),
                submits,
                admission,
                tts_cancellation=fence,
            )
            _, tts = projection.operations
            if tts.operation_id != operation_id:
                raise SessionUnavailableError
            accepted = tts.status in ("accepted", "running")
            requested_at = (
                fence.requested_at if accepted and fence is not None else self._now(connection)
            )
            if accepted and fence is None:
                record_tts_cancellation(
                    connection,
                    session,
                    pin,
                    TtsCancellationFence(submits[-1]["lease_id"], requested_at),
                )
            receipt = RealtimeTtsCancellation(
                operation_id, accepted, tts.status, tts.cleanup_state, requested_at
            )
            if key_digest is not None:
                record_tts_cancellation_receipt(connection, session, key_digest, receipt)
            return receipt

    def _cancel_deferred_operation(
        self,
        connection: SpeechConnection,
        session: RealtimeSession,
        pin: dict[str, Any],
        operation_id: str,
        key_digest: str | None,
    ) -> RealtimeTtsCancellation:
        if key_digest is not None:
            replay = find_tts_cancellation_receipt(connection, session, operation_id, key_digest)
            if replay is not None:
                return replay
        link = read_deferred_tts(connection, session)
        if link is None:
            raise SessionNotFoundError
        child = _read_deferred_child(connection, session, link, lock=True)
        child_pin = _find_connection(connection, child)
        if (
            child_pin is not None
            and connection.execute(
                LOCK_ADMISSION_ATTEMPT, (child_pin["operation_id"], child_pin["attempt_id"])
            ).fetchone()
            is None
        ):
            raise SessionUnavailableError
        tts, _ = self._project_deferred_child(connection, session, pin, child)
        if tts.operation_id != operation_id:
            raise SessionUnavailableError
        accepted = tts.status in ("accepted", "running")
        now = self._now(connection)
        requested_at = tts.cancellation_requested_at or now
        if accepted and tts.cancellation_requested_at is None:
            _request_session_close(connection, child, mode="abort", source="cancel", now=now)
        receipt = RealtimeTtsCancellation(
            operation_id, accepted, tts.status, tts.cleanup_state, requested_at
        )
        if key_digest is not None:
            record_tts_cancellation_receipt(connection, session, key_digest, receipt)
        return receipt

    def _project_connection(
        self, connection: SpeechConnection, session: RealtimeSession, pin: dict[str, Any]
    ) -> RealtimeSession:
        if session.plan.defers_duplex_tts:
            return self._project_deferred_parent(connection, session, pin)
        projection = project_closure(session, find_closure(connection, session))
        if not (
            session.plan.supports_public_review
            or session.plan.supports_public_tts
            or session.plan.supports_public_duplex
        ):
            return projection
        submits, admission = self._read_submits(connection, session, pin)
        fence = (
            find_tts_cancellation(connection, session, pin)
            if session.plan.supports_public_duplex
            else None
        )
        return project_operations(
            connection, projection, submits, admission, tts_cancellation=fence
        )

    def _project_deferred_parent(
        self, connection: SpeechConnection, parent: RealtimeSession, pin: dict[str, Any]
    ) -> RealtimeSession:
        asr = self._project_connection(connection, _deferred_parent_asr(parent), pin)
        if asr.operation is None:
            raise SessionUnavailableError
        operations: tuple[RealtimeOperation, ...] = (
            replace(
                asr.operation,
                operation_id=pin["operation_id"] + realtime_duplex_operation_suffix("asr"),
            ),
        )
        cleanup_complete = asr.cleanup_complete
        status, closed_at = asr.status, asr.closed_at
        link = read_deferred_tts(connection, parent)
        if link is not None:
            child = _read_deferred_child(connection, parent, link)
            tts, child_closed_at = self._project_deferred_child(connection, parent, pin, child)
            operations = (*operations, tts)
            if cleanup_complete:
                cleanup_complete = tts.cleanup_state == "complete"
                if not cleanup_complete:
                    status, closed_at = "draining", None
                elif tts.status == "failed":
                    status = "failed"
                if closed_at is not None and child_closed_at is not None:
                    closed_at = max(closed_at, child_closed_at)
        return replace(
            parent,
            status=status,
            closed_at=closed_at,
            cleanup_complete=cleanup_complete,
            close_mode=asr.close_mode,
            operations=operations,
        )

    def _project_deferred_child(
        self,
        connection: SpeechConnection,
        parent: RealtimeSession,
        parent_pin: dict[str, Any],
        child: RealtimeSession,
    ) -> tuple[RealtimeOperation, datetime | None]:
        operation_id = parent_pin["operation_id"] + realtime_duplex_operation_suffix("tts")
        pin = _find_connection(connection, child)
        if pin is None:
            current = _at_time(child, self._now(connection))
            terminal = current.closed_at is not None
            return (
                RealtimeOperation(
                    operation_id=operation_id,
                    session_id=parent.session_id,
                    status="cancelled" if terminal else "accepted",
                    cleanup_state="complete" if terminal else "pending",
                    created_at=child.created_at,
                    updated_at=current.closed_at or child.created_at,
                    kind="tts",
                    cancellation_requested_at=child.closed_at,
                ),
                current.closed_at,
            )
        closure = find_closure(connection, child)
        projected = self._project_connection(connection, child, pin)
        operation = projected.operation
        if operation is None or operation.kind != "tts":
            raise SessionUnavailableError
        return replace(
            operation,
            operation_id=operation_id,
            session_id=parent.session_id,
            cancellation_requested_at=(
                closure["requested_at"]
                if closure is not None and closure["close_mode"] == "abort"
                else None
            ),
        ), projected.closed_at

    def _read_submits(
        self, connection: SpeechConnection, session: RealtimeSession, pin: dict[str, Any]
    ) -> tuple[tuple[SubmitExecutionRequest, ...], RealtimeConnectionAdmission]:
        original = self._read_connection(connection, session, pin["connection_id"], pin)
        handoff = build_stream_handoff(
            session,
            original.receipt,
            original.request,
            original.stage_roles,
            max_command_bytes=self._max_command_bytes,
            submit_commands=original.submit_commands,
        )
        return build_realtime_submit_requests(handoff), original.receipt

    def reserve_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeConnectionAdmission:
        """Reserve the full recipe and bind its original connection in one transaction."""
        receipt, _ = self._reserve_connection(deployment_id, session_id, connection_id)
        return receipt

    def reserve_probe_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> tuple[RealtimeConnectionAdmission, bool]:
        """Return whether this caller committed the authorized probe admission."""
        if self._qualification_probe is None:
            raise SessionRejectedError("policy_or_resource_disabled")
        return self._reserve_connection(deployment_id, session_id, connection_id)

    def _reserve_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> tuple[RealtimeConnectionAdmission, bool]:
        probe = self._require_scope(
            deployment_id, session_id=session_id, connection_id=connection_id, admission=True
        )
        identifier(connection_id)
        prepare = self._prepare_connection
        if prepare is None:
            raise SessionUnavailableError
        try:
            with self._transaction(write=True) as connection:
                hint = _deferred_parent_asr(_find_session(connection, deployment_id, session_id))
                if probe is not None and hint.workspace_id != probe.workspace_id:
                    raise SessionUnavailableError
                revisions = realtime_binding_revisions(hint.plan)
                bindings = _binding_families(connection, revisions)
                # Both cancel and binding retirement use the shared keyed bucket table.
                # Take the binding bucket before the session row, even on replay.
                for binding_id in sorted(
                    set(bindings), key=lambda key: bucket_for_key(binding_lock_key(key))
                ):
                    lock_binding(connection, binding_id)
                session = _deferred_parent_asr(
                    _find_session(connection, deployment_id, session_id, lock=True)
                )
                if session.plan != hint.plan:
                    raise SessionUnavailableError
                pin = _find_connection(connection, session)
                if pin is not None:
                    original = self._read_connection(connection, session, connection_id, pin)
                    return original.receipt, False
                _require_connectable(session, self._now(connection))
                with connection.cursor() as cursor:
                    if any(
                        revision_is_disabled(cursor, binding_id, revision_id)
                        for binding_id, revision_id in zip(bindings, revisions, strict=True)
                    ):
                        raise SessionRejectedError("policy_or_resource_disabled")
                    command = prepare(cursor, session, connection_id)
                    child = session.session_id.startswith(DEFERRED_TTS_SESSION_PREFIX)
                    if child:
                        if connection_id != deferred_tts_connection_id(session.session_id):
                            raise SessionConflictError
                        command = replace(
                            command,
                            request=replace(
                                command.request,
                                deadline_at_us=min(
                                    command.request.deadline_at_us, to_epoch_us(session.expires_at)
                                ),
                            ),
                        )
                    identity = realtime_admission_identity(session, connection_id)
                    body = json.loads(command.business_command.document)
                    if (
                        command.request.identity != identity
                        or command.request.workspace_id != session.workspace_id
                        or command.request.binding_revision_id != revisions[0]
                        or command.request.manifest_id
                        != session.plan.command.get("capacity_manifest_id")
                        or command.request.service_class != "realtime"
                        or not _matches_connection_command(body, session, connection_id)
                    ):
                        raise SessionUnavailableError
                    clock = partial(self._now_us, connection)
                    check_waiter = None
                    ticket_deadline = None
                    if (
                        (self._shared_tts_slot or child)
                        and probe is None
                        and session.plan.supports_public_tts
                    ):
                        scope = (deployment_id, session_id)
                        owner = realtime_tts_slot_owner(connection, scope)
                        if owner is not None and owner != identity.operation_id:
                            raise SessionConflictError
                        ticket = build_tts_slot_ticket(command, realtime_session=scope)
                        if ticket.pool_id != REALTIME_TTS_POOL:
                            raise SessionUnavailableError
                        ticket = replace(
                            ticket,
                            deadline_at_us=min(
                                ticket.deadline_at_us, to_epoch_us(session.expires_at)
                            ),
                        )
                        ticket_deadline = enroll_tts_slot(cursor, ticket, clock=clock)
                        ticket = replace(ticket, deadline_at_us=ticket_deadline)
                        check_waiter = partial(require_tts_slot_turn, cursor, ticket, clock=clock)
                    prepared = prepare_admission(command, max_command_bytes=self._max_command_bytes)
                    admitted_at: datetime | None = None

                    def record_admission() -> None:
                        nonlocal admitted_at
                        admitted_at = self._now(connection)
                        _require_connectable(session, admitted_at)
                        if (
                            ticket_deadline is not None
                            and to_epoch_us(admitted_at) >= ticket_deadline
                        ):
                            raise SessionRejectedError("realtime_session_expired")
                        cursor.execute(
                            _INSERT_CONNECTION,
                            (
                                deployment_id,
                                session_id,
                                connection_id,
                                REALTIME_INITIAL_STREAM_EPOCH,
                                identity.operation_id,
                                identity.attempt_id,
                                prepared.request_digest,
                                admitted_at,
                            ),
                        )
                        if probe is not None:
                            probe.record_admission(
                                cursor, session, prepared, clock=lambda: self._now_us(connection)
                            )

                    result = self._try_connection_admission(
                        connection,
                        cursor,
                        prepared,
                        clock=clock,
                        record_admission=record_admission,
                        check_waiter=check_waiter,
                    )
                if result is not None:
                    # An earlier admission without its atomic connection pin is inconsistent.
                    if result.outcome != "committed" or result.fact is None or admitted_at is None:
                        raise SessionUnavailableError
                    _require_connectable(session, self._now(connection))
                    receipt = RealtimeConnectionAdmission(
                        connection_id, REALTIME_INITIAL_STREAM_EPOCH, admitted_at, result.fact
                    )
                    if session.plan.supports_public_tts or (
                        session.plan.command.get("task_kind") == REALTIME_DUPLEX_TASK_KIND
                    ):
                        handoff = build_stream_handoff(
                            session,
                            receipt,
                            command.request,
                            body.get("stage_roles"),
                            max_command_bytes=self._max_command_bytes,
                            submit_commands=body.get("submit_commands"),
                        )
                        build_realtime_submit_requests(handoff)
                    return receipt, True
            # A known wait commits the ticket. A failed or unknown write exits via _transaction.
            raise RealtimeTtsSlotWaitingError
        except AdmissionRejectedError as refusal:
            raise SessionRejectedError(refusal.code) from None
        except SessionRejectedError, SessionConflictError:
            raise
        except KeyError, TypeError, ValueError, OverflowError, RecursionError:
            raise SessionUnavailableError from None

    def _try_connection_admission(
        self,
        connection: SpeechConnection,
        cursor: SpeechCursor,
        prepared: PreparedAdmission,
        *,
        clock: Callable[[], int],
        record_admission: Callable[[], None],
        check_waiter: Callable[[], None] | None,
    ) -> AdmissionResult | None:
        # Keep the durable wait when a known capacity refusal rolls back tentative writes.
        savepoint = connection.transaction() if check_waiter is not None else nullcontext()
        try:
            with savepoint:
                return admit_in_transaction(
                    cursor,
                    prepared,
                    clock=clock,
                    max_command_bytes=self._max_command_bytes,
                    record_admission=record_admission,
                    check_waiter=check_waiter,
                )
        except AdmissionRejectedError as exc:
            if check_waiter is None or exc.code not in ("capacity_exhausted", "version_conflict"):
                raise
            return None

    def query_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeConnectionAdmission:
        """Read the original connection after an uncertain admission commit."""
        _, original = self._query_connection(deployment_id, session_id, connection_id)
        return original.receipt

    def read_stream_handoff(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeStreamHandoff:
        """Recover the private stages for the original connection without reserving again."""
        session, original = self._query_connection(deployment_id, session_id, connection_id)
        return build_stream_handoff(
            session,
            original.receipt,
            original.request,
            original.stage_roles,
            max_command_bytes=self._max_command_bytes,
            submit_commands=original.submit_commands,
        )

    def _query_connection(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> tuple[RealtimeSession, _OriginalConnection]:
        self._require_scope(deployment_id, session_id=session_id, connection_id=connection_id)
        identifier(connection_id)
        with self._transaction(write=False) as connection:
            session = _deferred_parent_asr(_find_session(connection, deployment_id, session_id))
            pin = _find_connection(connection, session)
            if pin is None:
                raise SessionOutcomeUnknownError
            return session, self._read_connection(connection, session, connection_id, pin)

    def _read_connection(
        self,
        connection: SpeechConnection,
        session: RealtimeSession,
        connection_id: str,
        pin: dict[str, Any],
    ) -> _OriginalConnection:
        probe = self._require_scope(
            session.deployment_id, session_id=session.session_id, connection_id=connection_id
        )
        if pin["connection_id"] != connection_id:
            raise SessionConflictError
        identity = realtime_admission_identity(session, connection_id)
        admitted_at = pin["admitted_at"]
        if (
            session.closed_at is not None
            or pin["stream_epoch"] != REALTIME_INITIAL_STREAM_EPOCH
            or (pin["operation_id"], pin["attempt_id"])
            != (identity.operation_id, identity.attempt_id)
            or not session.created_at <= admitted_at < session.expires_at
            or (probe is not None and session.workspace_id != probe.workspace_id)
        ):
            raise SessionUnavailableError
        authority = connection.execute(
            "SELECT request_document, request_digest FROM admission_operations "
            "WHERE operation_id = ?",
            (identity.operation_id,),
        ).fetchone()
        try:
            if authority is None or not isinstance(authority["request_document"], str):
                raise SessionUnavailableError
            document = authority["request_document"]
            if len(document.encode()) > self._max_command_bytes:
                raise SessionUnavailableError
            body = json.loads(document)
            canonical = business_command_from_value(body, max_command_bytes=self._max_command_bytes)
            if (
                canonical.document != document
                or canonical.request_digest != authority["request_digest"]
                or not _matches_connection_command(body, session, connection_id)
            ):
                raise SessionUnavailableError
            with connection.cursor() as cursor:
                original = read_original_with_request(
                    cursor,
                    identity,
                    max_command_bytes=self._max_command_bytes,
                    request_digest=pin["admission_request_digest"],
                )
                if probe is not None:
                    probe.verify_replay(cursor, identity, pin["admission_request_digest"])
        except AdmissionRejectedError, ValueError, TypeError, KeyError, RecursionError:
            raise SessionUnavailableError from None
        if original is None:
            raise SessionUnavailableError
        fact, request = original
        if request.job.request_digest != canonical.request_digest:
            raise SessionUnavailableError
        # The attempt's accounting version can advance through cleanup. The
        # connection receipt preserves the original reservation version.
        receipt = RealtimeConnectionAdmission(
            connection_id,
            REALTIME_INITIAL_STREAM_EPOCH,
            admitted_at,
            replace(fact, version=INITIAL_ADMISSION_VERSION),
        )
        return _OriginalConnection(
            receipt, request, body.get("stage_roles"), body.get("submit_commands")
        )

    def cancel(
        self, deployment_id: str, session_id: str, mode: CancelMode, key_digest: str | None
    ) -> RealtimeSession:
        self._require_scope(deployment_id, session_id=session_id)
        _require_public_session_id(session_id)
        with self._transaction(write=True) as connection:
            if key_digest is not None:
                # Workspace is fixed for the opaque route identity. Resolve it before
                # the key lock, then judge state under the row lock.
                original = _find_session(connection, deployment_id, session_id)
                _lock_key(connection, deployment_id, original.workspace_id, "cancel", key_digest)
                digest = canonical_digest({"session_id": session_id, "mode": mode})
                receipt = _find_receipt(
                    connection, deployment_id, original.workspace_id, "cancel", key_digest, digest
                )
                if receipt is not None:
                    if receipt["session_id"] != session_id:
                        raise SessionConflictError
                    current = _find_session(connection, deployment_id, session_id)
                    return self._cancel_projection(
                        connection, current, _replay_receipt(current, receipt)
                    )
            else:
                digest = None

            stored = _find_session(connection, deployment_id, session_id, lock=True)
            now = self._now(connection)
            pin = _find_connection(connection, stored)
            if pin is not None:
                close = request_closure(
                    connection,
                    stored,
                    find_closure(connection, stored),
                    pin=pin,
                    mode=mode,
                    source="cancel",
                    now=now,
                )
                outcome = project_closure(stored, close)
                if stored.plan.defers_duplex_tts:
                    _close_deferred_tts(
                        connection, stored, mode=close["close_mode"], source="cancel", now=now
                    )
                    outcome = self._project_deferred_parent(connection, stored, pin)
            else:
                outcome = _at_time(stored, now)
            if outcome.status == "created":
                outcome = _close_unadmitted(connection, stored, now)
            if key_digest is not None and digest is not None:
                _record_receipt(connection, outcome, "cancel", key_digest, digest)
            return self._cancel_projection(connection, stored, outcome)

    def _cancel_projection(
        self, connection: SpeechConnection, session: RealtimeSession, snapshot: RealtimeSession
    ) -> RealtimeSession:
        # Early receipts retain the original 202 or unadmitted response. A settled
        # admitted receipt reuses the immutable terminal projection at its recorded time.
        if not snapshot.cleanup_complete:
            return snapshot
        pin = _find_connection(connection, session)
        if pin is None:
            raise SessionUnavailableError
        result = self._project_connection(connection, session, pin)
        if not result.cleanup_complete or result.closed_at != snapshot.closed_at:
            raise SessionUnavailableError
        return result

    def request_disconnect(
        self, deployment_id: str, session_id: str, connection_id: str
    ) -> RealtimeSession:
        """Persist disconnection for the specific admitted socket."""
        self._require_scope(deployment_id, session_id=session_id, connection_id=connection_id)
        identifier(connection_id)
        with self._transaction(write=True) as connection:
            session = _find_session(connection, deployment_id, session_id, lock=True)
            pin = _find_connection(connection, session)
            if pin is None:
                owner = (
                    realtime_tts_slot_owner(connection, (deployment_id, session_id))
                    if session.plan.supports_public_tts
                    and (
                        self._shared_tts_slot
                        or session.session_id.startswith(DEFERRED_TTS_SESSION_PREFIX)
                    )
                    else None
                )
                if owner != realtime_admission_identity(session, connection_id).operation_id:
                    raise SessionConflictError
                now = self._now(connection)
                current = _at_time(session, now)
                if current.status == "created":
                    return _close_unadmitted(connection, current, now)
                return current
            if pin["connection_id"] != connection_id:
                raise SessionConflictError
            closing = request_closure(
                connection,
                session,
                find_closure(connection, session),
                pin=pin,
                mode="abort",
                source="disconnect",
                now=self._now(connection),
            )
            if session.plan.defers_duplex_tts:
                _close_deferred_tts(
                    connection,
                    session,
                    mode=closing["close_mode"],
                    source="disconnect",
                    now=self._now(connection),
                )
            return project_closure(session, closing)

    def closure_candidates(
        self, deployment_id: str, *, after_session_id: str | None = None, limit: int = 64
    ) -> tuple[str, ...]:
        """Return pending stage or session cleanup and overdue execution in key order."""
        self._require_scope(deployment_id)
        if type(limit) is not int or not 1 <= limit <= 256:
            raise ValueError("Realtime cleanup needs a bounded page")
        with self._transaction(write=False) as connection:
            return closure_candidates(
                connection,
                deployment_id,
                after_session_id=after_session_id or "",
                now_us=self._now_us(connection),
                limit=limit,
            )

    def abort_targets(
        self, deployment_id: str, session_id: str, *, gateway_id: str, host_node_id: str
    ) -> tuple[RealtimeAbortTarget, ...]:
        """Read durable abort targets before any call to the original Gateway."""
        self._require_scope(deployment_id, session_id=session_id)
        for value in (deployment_id, session_id, gateway_id, host_node_id):
            identifier(value)
        with self._transaction(write=False) as connection:
            return read_abort_targets(
                connection,
                deployment_id,
                session_id,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
            )

    def reconcile_closure(
        self, deployment_id: str, session_id: str, releases: LeaseTransactions
    ) -> RealtimeSession:
        """Settle an isolated stage or close after all original leases settle."""
        self._require_scope(deployment_id, session_id=session_id)
        with self._transaction(write=True) as connection:
            session = _find_session(connection, deployment_id, session_id, lock=True)
            now = self._now(connection)
            pin = _find_connection(connection, session)
            if pin is None:
                return _at_time(session, now)
            closing = find_closure(connection, session)
            if closing is not None and closing["settled_at"] is not None:
                return project_closure(session, closing)
            fence = find_tts_cancellation(connection, session, pin)
            cancelled_tts_lease_id = fence.lease_id if fence is not None else None
            leases = read_closure_leases(
                connection,
                session,
                pin,
                clock=lambda: self._now(connection),
                cancelled_tts_lease_id=cancelled_tts_lease_id,
            )
            if leases.deadline_at_us <= to_epoch_us(now):
                closing = request_closure(
                    connection,
                    session,
                    closing,
                    pin=pin,
                    mode="abort",
                    source="deadline",
                    now=now,
                )
                if session.plan.defers_duplex_tts:
                    _close_deferred_tts(
                        connection, session, mode=closing["close_mode"], source="deadline", now=now
                    )
            if closing is None and fence is None:
                return project_closure(session, None)
            full_closure = closing is not None

        # Each release preserves the shared resource lock order and checks the
        # current gateway evidence while holding the original lease lock.
        for request in leases.pending:
            if full_closure or request.lease_id == cancelled_tts_lease_id:
                releases.release_lease(request)

        with self._transaction(write=True) as connection:
            session = _find_session(connection, deployment_id, session_id, lock=True)
            current_pin = _find_connection(connection, session)
            closing = find_closure(connection, session)
            if current_pin is None or current_pin != pin or (full_closure and closing is None):
                raise SessionUnavailableError
            if closing is not None and closing["settled_at"] is not None:
                return project_closure(session, closing)
            current_fence = find_tts_cancellation(connection, session, current_pin)
            if fence is not None and current_fence != fence:
                raise SessionUnavailableError
            leases = read_closure_leases(
                connection,
                session,
                current_pin,
                clock=lambda: self._now(connection),
                cancelled_tts_lease_id=(current_fence.lease_id if current_fence else None),
            )
            if closing is None:
                if current_fence is None:
                    raise SessionUnavailableError
                pending = any(
                    request.lease_id == current_fence.lease_id for request in leases.pending
                )
                return replace(
                    project_closure(session, None),
                    tts_cancellation_state="pending" if pending else "complete",
                )
            if leases.pending:
                return project_closure(session, closing)
            return mark_settled(connection, session, self._now(connection))


def _lock_key(
    connection: SpeechConnection,
    deployment_id: str,
    workspace_id: str,
    operation: _KeyedOperation,
    key_digest: str,
) -> None:
    # A bucket collision only adds waiting. The receipt's full key adjudicates
    # ownership, and the transaction sees a committed winner after acquiring the lock.
    key = "speechnexus:realtime-session:" + canonical_digest(
        [deployment_id, workspace_id, operation, key_digest]
    )
    acquire_in(connection, key=key, table=COORDINATION_KEYED_LOCK_TABLE)


def _find_receipt(
    connection: SpeechConnection,
    deployment_id: str,
    workspace_id: str,
    operation: _Operation,
    key_digest: str,
    request_digest: str,
) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT request_digest, session_id, result_status, result_closed_at "
        "FROM speech_realtime_session_receipts "
        "WHERE deployment_id = ? AND workspace_id = ? AND operation = ? AND key_digest = ?",
        (deployment_id, workspace_id, operation, key_digest),
    ).fetchone()
    if row is not None and row["request_digest"] != request_digest:
        raise SessionConflictError
    return row


def _record_receipt(
    connection: SpeechConnection,
    session: RealtimeSession,
    operation: _Operation,
    key_digest: str,
    request_digest: str,
) -> None:
    connection.execute(
        _INSERT_RECEIPT,
        (
            session.deployment_id,
            session.workspace_id,
            operation,
            key_digest,
            request_digest,
            session.session_id,
            session.status,
            session.closed_at,
        ),
    )


def _find_session(
    connection: SpeechConnection, deployment_id: str, session_id: str, *, lock: bool = False
) -> RealtimeSession:
    statement = (
        "SELECT " + _SESSION_COLUMNS + " FROM speech_realtime_sessions "
        "WHERE deployment_id = ? AND session_id = ?"
    )
    if lock:
        statement += " FOR UPDATE"
    row = connection.execute(statement, (deployment_id, session_id)).fetchone()
    if row is None:
        raise SessionNotFoundError
    return RealtimeSession(
        session_id=row["session_id"],
        deployment_id=row["deployment_id"],
        workspace_id=row["workspace_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        plan=SessionPlan(row["effective_configuration"], row["limits"], row["command"]),
        status="created" if row["closed_at"] is None else "closed",
        closed_at=row["closed_at"],
    )


def _find_operation_session(
    connection: SpeechConnection, deployment_id: str, original_id: str
) -> str:
    rows = connection.execute(
        "SELECT session_id FROM speech_realtime_session_connections "
        "WHERE deployment_id = ? AND operation_id = ?",
        (deployment_id, original_id),
    ).fetchmany(2)
    if not rows:
        raise SessionNotFoundError
    if len(rows) != 1 or not isinstance(session_id := rows[0]["session_id"], str):
        raise SessionUnavailableError
    return session_id


def _find_connection(
    connection: SpeechConnection, session: RealtimeSession
) -> dict[str, Any] | None:
    return connection.execute(
        "SELECT connection_id, stream_epoch, operation_id, attempt_id, "
        "admission_request_digest, admitted_at FROM speech_realtime_session_connections "
        "WHERE deployment_id = ? AND session_id = ?",
        (session.deployment_id, session.session_id),
    ).fetchone()


def _matches_connection_command(body: Any, session: RealtimeSession, connection_id: str) -> bool:
    if not isinstance(body, dict):
        return False
    expected = realtime_connection_command(session, connection_id)
    if (
        session.plan.supports_public_tts
        or session.plan.command.get("task_kind") == REALTIME_DUPLEX_TASK_KIND
    ):
        stage_roles = body.get("stage_roles")
        if not isinstance(stage_roles, dict):
            return False
        expected.update(realtime_submit_pins(session, connection_id, stage_roles))
    return canonical_digest({key: body.get(key) for key in expected}) == canonical_digest(expected)


def _binding_families(connection: SpeechConnection, revisions: tuple[str, ...]) -> tuple[str, ...]:
    families = []
    for revision_id in revisions:
        binding = connection.execute(
            "SELECT binding_id FROM speech_binding_revisions WHERE revision_id = ?",
            (revision_id,),
        ).fetchone()
        if binding is None:
            raise SessionUnavailableError
        families.append(binding["binding_id"])
    return tuple(families)


def _require_connectable(session: RealtimeSession, now: datetime) -> None:
    if session.closed_at is not None:
        raise SessionRejectedError("realtime_session_closed")
    if now >= session.expires_at:
        raise SessionRejectedError("realtime_session_expired")
    if now < session.created_at:
        raise SessionUnavailableError


def _at_time(session: RealtimeSession, now: datetime) -> RealtimeSession:
    if session.status == "created" and now >= session.expires_at:
        return replace(session, status="expired", closed_at=session.expires_at)
    return session


def _require_public_session_id(session_id: str) -> None:
    if session_id.startswith(DEFERRED_TTS_SESSION_PREFIX):
        raise SessionNotFoundError


def _deferred_parent_asr(session: RealtimeSession) -> RealtimeSession:
    if not session.plan.defers_duplex_tts:
        return session
    return replace(session, plan=realtime_component_plan(session.plan, "asr"))


def _read_deferred_child(
    connection: SpeechConnection,
    parent: RealtimeSession,
    link: DeferredTts,
    *,
    lock: bool = False,
) -> RealtimeSession:
    child = _find_session(connection, parent.deployment_id, link.child_session_id, lock=lock)
    if (
        not child.session_id.startswith(DEFERRED_TTS_SESSION_PREFIX)
        or child.workspace_id != parent.workspace_id
        or child.plan != realtime_component_plan(parent.plan, "tts")
    ):
        raise SessionUnavailableError
    return child


def _close_deferred_tts(
    connection: SpeechConnection,
    parent: RealtimeSession,
    *,
    mode: CancelMode,
    source: CloseSource,
    now: datetime,
) -> None:
    link = read_deferred_tts(connection, parent)
    if link is not None:
        child = _read_deferred_child(connection, parent, link, lock=True)
        _request_session_close(connection, child, mode=mode, source=source, now=now)


def _request_session_close(
    connection: SpeechConnection,
    session: RealtimeSession,
    *,
    mode: CancelMode,
    source: CloseSource,
    now: datetime,
) -> None:
    pin = _find_connection(connection, session)
    if pin is not None:
        request_closure(
            connection,
            session,
            find_closure(connection, session),
            pin=pin,
            mode=mode,
            source=source,
            now=now,
        )
    elif _at_time(session, now).status == "created":
        _close_unadmitted(connection, session, now)


def _close_unadmitted(
    connection: SpeechConnection, session: RealtimeSession, now: datetime
) -> RealtimeSession:
    closed_at = max(session.created_at, now)
    updated = connection.execute(
        "UPDATE speech_realtime_sessions SET closed_at = ? "
        "WHERE deployment_id = ? AND session_id = ? AND closed_at IS NULL",
        (closed_at, session.deployment_id, session.session_id),
    )
    if updated.rowcount != 1:
        raise SessionUnavailableError
    return replace(session, status="closed", closed_at=closed_at)


def _replay_receipt(session: RealtimeSession, receipt: dict[str, Any]) -> RealtimeSession:
    status = receipt["result_status"]
    return replace(
        session,
        status=status,
        closed_at=receipt["result_closed_at"],
        # Pre-admission cancellation writes the session's own closed_at.
        # A closed receipt while that column is empty belongs to a settled pin.
        cleanup_complete=status == "closed" and session.closed_at is None,
    )
