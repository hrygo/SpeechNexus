"""PostgreSQL submit ledger: one short transaction per call, no engine call inside it.

Only a deadlock or serialization failure the database already rolled back is retried, at
most three times with jitter inside the original budget. A lost connection or commit
acknowledgment is reported as an unknown outcome, because repeating the write could
dispatch a second execution while quoting the same identity.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, TypeVar, cast

from speechnexus_gateway.application.realtime_asr_segments import (
    RealtimeAsrSegmentDispatch,
    RealtimeAsrSegmentIntent,
)
from speechnexus_gateway.application.realtime_tts_text import (
    RealtimeTtsTextCommand,
    RealtimeTtsTextReceipt,
)
from speechnexus_gateway.application.realtime_tts_units import (
    RealtimeTtsRetirementCandidate,
    RealtimeTtsUnitDispatch,
    RealtimeTtsUnitIntent,
    RealtimeTtsUnitTerminal,
)
from speechnexus_gateway.domain.abort_intent import (
    AbortClaimRefusal,
    AbortDispatchClaim,
    AbortDispatchResult,
    AbortExecutionRequest,
)
from speechnexus_gateway.domain.command_redaction import (
    AuthorizedCommandRedaction,
    CommandRedactionResult,
)
from speechnexus_gateway.domain.fencing import BarrierSnapshot, IngressFence
from speechnexus_gateway.domain.instance_drain import DrainInventory, InstanceIdentity
from speechnexus_gateway.domain.instance_reclaim import ReclaimRecord
from speechnexus_gateway.domain.observation import RecordExecutionObservation
from speechnexus_gateway.domain.output_intervals import (
    OutputIntervalConflictError,
    OutputIntervalRecord,
    OutputIntervalWrite,
)
from speechnexus_gateway.domain.realtime_stream import (
    TTS_REALTIME_POOL_ID,
    RealtimeStreamClaim,
    RealtimeStreamIdentity,
    RealtimeTtsClaim,
)
from speechnexus_gateway.domain.recovery import (
    ExecutionSnapshot,
    MarkExecutionUnknown,
    RejectExecutionBeforeEngine,
)
from speechnexus_gateway.domain.submission import (
    RecordStop,
    StopEvidenceConflictError,
    SubmissionIntent,
    SubmissionIntentExistsError,
    SubmissionOutcomeUnknownError,
    SubmissionStoreError,
    SubmissionStoreUnavailableError,
    SubmitRequest,
)
from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget
from speechnexus_gateway.infrastructure.abort_intent_sql import (
    claim_abort,
    receive_abort,
    record_abort_dispatch,
)
from speechnexus_gateway.infrastructure.abort_recovery_sql import take_due_aborts
from speechnexus_gateway.infrastructure.barrier_sql import (
    read_barrier,
    seal_barrier_in_transaction,
)
from speechnexus_gateway.infrastructure.cancellation_fence_sql import (
    cancellation_fence_present,
    has_realtime_submit_pin,
    realtime_cancellation_fence_present,
)
from speechnexus_gateway.infrastructure.command_redaction_sql import (
    redact_execution_command_in_transaction,
)
from speechnexus_gateway.infrastructure.drain_sql import (
    read_drain_inventory as read_drain_inventory_rows,
)
from speechnexus_gateway.infrastructure.drain_sql import (
    read_instance_identity as read_instance_identity_row,
)
from speechnexus_gateway.infrastructure.drain_sql import (
    read_reclaim_record as read_reclaim_record_row,
)
from speechnexus_gateway.infrastructure.observation_sql import (
    record_execution_observation_in_transaction,
)
from speechnexus_gateway.infrastructure.original_command_sql import read_original_request
from speechnexus_gateway.infrastructure.output_interval_sql import (
    append_interval_in_transaction,
    read_output_interval,
)
from speechnexus_gateway.infrastructure.postgres_pool import GatewayPool
from speechnexus_gateway.infrastructure.realtime_asr_close_sql import (
    RealtimeAsrCloseCursor,
    finalize_realtime_asr_in_transaction,
    list_closing_realtime_asr_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_asr_segment_sql import (
    begin_realtime_asr_segment_in_transaction,
    check_realtime_asr_final_in_transaction,
    record_realtime_asr_segment_terminal_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_stream_sql import (
    check_realtime_stream_in_transaction,
    check_realtime_tts_delivery_in_transaction,
    claim_realtime_stream_in_transaction,
    claim_realtime_tts_stream_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_tts_close_sql import (
    finalize_realtime_tts_in_transaction,
    list_closing_realtime_tts_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_tts_retirement_sql import (
    list_realtime_tts_retirement_candidates_in_transaction,
    record_realtime_tts_retirement_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_tts_text_sql import (
    accept_realtime_tts_text_in_transaction,
)
from speechnexus_gateway.infrastructure.realtime_tts_unit_sql import (
    append_realtime_tts_pcm_in_transaction,
    begin_realtime_tts_unit_in_transaction,
    complete_realtime_tts_delivery_in_transaction,
    record_realtime_tts_unit_terminal_in_transaction,
)
from speechnexus_gateway.infrastructure.recovery_sql import (
    mark_execution_unknown_in_transaction,
    reject_execution_before_engine_in_transaction,
)
from speechnexus_gateway.infrastructure.stop_sql import record_stop_in_transaction
from speechnexus_gateway.infrastructure.submit_sql import (
    SubmitCursor,
    check_file_start_in_transaction,
    create_submit_in_transaction,
    from_unix_micros,
    list_quarantined_intents,
    list_unfinished_intents,
    read_submit_intent,
)
from speechnexus_portable_sql.clock import ClockReader
from speechnexus_portable_sql.clock import now_us as _portable_now_us
from speechnexus_portable_sql.transaction import is_savepoint_control
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

_Result = TypeVar("_Result")


class _BudgetExpiredError(Exception):
    """Raised before commit; the connection context rolls the transaction back."""


class _DeadlineCursor:
    """Bounds every statement by the submit budget that is left."""

    def __init__(self, cursor: SubmitCursor, deadline: float) -> None:
        self._cursor = cursor
        self._deadline = deadline

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    def execute(self, query: str, parameters: tuple[object, ...] = ()) -> object:
        if is_savepoint_control(query):
            # A savepoint rollback is the *only* statement that works in an aborted
            # transaction; arming the timeout first would fail and take the whole
            # submit transaction with it, so control statements run unarmed.
            return self._cursor.execute(query, parameters)
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise _BudgetExpiredError
        self._cursor.execute(
            "SELECT set_config('statement_timeout', ?, true)",
            (str(max(1, int(remaining * 1000))),),
        )
        return self._cursor.execute(query, parameters)

    def fetchall(self) -> list[dict[str, Any]]:
        return self._cursor.fetchall()

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        return cast(RealtimeAsrCloseCursor, self._cursor).fetchmany(size)

    def fetchone(self) -> dict[str, Any] | None:
        rows = self.fetchall()
        return rows[0] if rows else None

    def clock(self) -> datetime:
        # 「现在」只从便携时钟读一次;语句里不再有品牌函数。
        return from_unix_micros(_portable_now_us(cast(ClockReader, self)))


class PostgresSubmissionLedger:
    """Implements the gateway's ``SubmissionLedger`` port on the frozen tables."""

    def __init__(
        self,
        pool: GatewayPool,
        *,
        timeout_seconds: float = 3,
        max_attempts: int = 3,
        enforce_binding_barrier: bool = False,
    ) -> None:
        if not 0 < timeout_seconds <= 30 or not 1 <= max_attempts <= 3:
            raise ValueError("Submit transactions need bounded deadlines and retries")
        self._pool = pool
        self._deadline_seconds = timeout_seconds
        self._max_attempts = max_attempts
        self._enforce_binding_barrier = enforce_binding_barrier
        self.durable_abort_enabled = False

    def get(self, submit_intent_id: str) -> SubmissionIntent | None:
        return self._run(
            read_only=True,
            work=lambda cursor: read_submit_intent(cursor, submit_intent_id),
        )

    def read_request(self, intent: SubmissionIntent, *, max_document_bytes: int) -> SubmitRequest:
        return self._run(
            read_only=True,
            work=lambda cursor: read_original_request(
                cursor, intent, max_document_bytes=max_document_bytes
            ),
        )

    def list_quarantined(
        self,
        *,
        gateway_id: str,
        host_node_id: str,
        limit: int,
        after_submit_intent_id: str | None = None,
    ) -> list[SubmissionIntent]:
        return self._run(
            read_only=True,
            work=lambda cursor: list_quarantined_intents(
                cursor,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                limit=limit,
                after_submit_intent_id=after_submit_intent_id,
            ),
        )

    def query_outcome(self, submit_intent_id: str) -> ExecutionSnapshot | None:
        intent = self.get(submit_intent_id)
        return None if intent is None else ExecutionSnapshot(intent)

    def is_realtime_tts_submit(self, intent: SubmissionIntent) -> bool:
        if intent.identity.pool_id != TTS_REALTIME_POOL_ID:
            return False
        return self._run(
            read_only=True,
            work=lambda cursor: has_realtime_submit_pin(cursor, intent.identity),
        )

    def list_unfinished(
        self, *, gateway_id: str, host_node_id: str, limit: int
    ) -> list[SubmissionIntent]:
        return self._run(
            read_only=True,
            work=lambda cursor: list_unfinished_intents(
                cursor,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                limit=limit,
                pinned_tts_authority=self._enforce_binding_barrier,
            ),
        )

    def check_file_start(self, intent: SubmissionIntent) -> SubmissionIntent:
        return self._run(
            read_only=False,
            work=lambda cursor: check_file_start_in_transaction(
                cursor, intent, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def mark_execution_unknown(self, request: MarkExecutionUnknown) -> SubmissionIntent:
        return self._run(
            read_only=False,
            work=lambda cursor: mark_execution_unknown_in_transaction(
                cursor, request, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def reject_execution_before_engine(
        self, request: RejectExecutionBeforeEngine
    ) -> SubmissionIntent:
        return self._run(
            read_only=False,
            work=lambda cursor: reject_execution_before_engine_in_transaction(
                cursor, request, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def receive_abort(self, request: AbortExecutionRequest) -> None:
        self._run(
            read_only=False,
            work=lambda cursor: receive_abort(
                cursor, request, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def claim_abort(
        self, request: AbortExecutionRequest, *, attempt_id: str, lease_ms: int
    ) -> AbortDispatchClaim | AbortClaimRefusal:
        return self._run(
            read_only=False,
            work=lambda cursor: claim_abort(
                cursor,
                request,
                attempt_id=attempt_id,
                lease_ms=lease_ms,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def record_abort_dispatch(self, result: AbortDispatchResult) -> bool:
        return self._run(
            read_only=False,
            work=lambda cursor: record_abort_dispatch(
                cursor, result, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def take_due_aborts(
        self, *, gateway_id: str, host_node_id: str, limit: int
    ) -> list[AbortExecutionRequest]:
        return self._run(
            read_only=False,
            work=lambda cursor: take_due_aborts(
                cursor,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                limit=limit,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def add(self, intent: SubmissionIntent, *, request_document: str) -> SubmissionIntent | None:
        return self._run(
            read_only=False,
            work=lambda cursor: create_submit_in_transaction(
                cursor,
                intent,
                request_document,
                clock=cast(_DeadlineCursor, cursor).clock,
                enforce_binding_barrier=self._enforce_binding_barrier,
                cancellation_fence=lambda cursor, identity: cancellation_fence_present(
                    cursor, identity.operation_id
                ),
                realtime_cancellation_fence=realtime_cancellation_fence_present,
            ),
        )

    def claim_realtime_stream(
        self,
        opening: RealtimeStreamIdentity,
        *,
        gateway_id: str,
        host_node_id: str,
        pcm_sample_rate_hz: int | None = None,
        required_stage_role: str | None = None,
        validate_request: Callable[[SubmitRequest], None] | None = None,
    ) -> RealtimeStreamClaim:
        """Claim the original submit once, after checking current execution authority."""
        return self._run(
            read_only=False,
            work=lambda cursor: claim_realtime_stream_in_transaction(
                cursor,
                opening,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
                pcm_sample_rate_hz=pcm_sample_rate_hz,
                required_stage_role=required_stage_role,
                validate_request=validate_request,
            ),
        )

    def check_realtime_stream(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> None:
        """Take the same durable authority locks as the original stream claim."""
        self._run(
            read_only=False,
            work=lambda cursor: check_realtime_stream_in_transaction(
                cursor,
                opening,
                claim,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def begin_realtime_asr_segment(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        intent: RealtimeAsrSegmentIntent,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> RealtimeAsrSegmentDispatch:
        return self._run(
            read_only=False,
            work=lambda cursor: begin_realtime_asr_segment_in_transaction(
                cursor,
                opening,
                claim,
                intent,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def check_realtime_asr_final(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        dispatch: RealtimeAsrSegmentDispatch,
        *,
        gateway_id: str,
        host_node_id: str,
        draining: bool,
    ) -> bool:
        return self._run(
            read_only=False,
            work=lambda cursor: check_realtime_asr_final_in_transaction(
                cursor,
                opening,
                claim,
                dispatch,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
                draining=draining,
            ),
        )

    def record_realtime_asr_segment_terminal(
        self,
        dispatch: RealtimeAsrSegmentDispatch,
        *,
        engine_request_id: str,
        policy_digest: str,
        gateway_id: str,
        host_node_id: str,
    ) -> None:
        self._run(
            read_only=False,
            work=lambda cursor: record_realtime_asr_segment_terminal_in_transaction(
                cursor,
                dispatch,
                engine_request_id=engine_request_id,
                policy_digest=policy_digest,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def list_closing_realtime_asr(
        self,
        *,
        gateway_id: str,
        host_node_id: str,
        limit: int,
        after_submit_intent_id: str | None = None,
    ) -> tuple[str, ...]:
        return self._run(
            read_only=True,
            work=lambda cursor: list_closing_realtime_asr_in_transaction(
                cast(_DeadlineCursor, cursor),
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                limit=limit,
                after_submit_intent_id=after_submit_intent_id,
            ),
        )

    def claim_realtime_tts_stream(
        self,
        opening: RealtimeStreamIdentity,
        *,
        gateway_id: str,
        host_node_id: str,
        pcm_sample_rate_hz: int,
        input_credit_codepoints: int,
        max_message_bytes: int,
        gateway_policy_digest: str,
        validate_request: Callable[[SubmitRequest], None] | None = None,
    ) -> RealtimeTtsClaim:
        return self._run(
            read_only=False,
            work=lambda cursor: claim_realtime_tts_stream_in_transaction(
                cursor,
                opening,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
                pcm_sample_rate_hz=pcm_sample_rate_hz,
                input_credit_codepoints=input_credit_codepoints,
                max_message_bytes=max_message_bytes,
                gateway_policy_digest=gateway_policy_digest,
                validate_request=validate_request,
            ),
        )

    def list_closing_realtime_tts(
        self,
        *,
        gateway_id: str,
        host_node_id: str,
        limit: int,
        after_submit_intent_id: str | None = None,
    ) -> tuple[str, ...]:
        return self._run(
            read_only=True,
            work=lambda cursor: list_closing_realtime_tts_in_transaction(
                cursor,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                limit=limit,
                after_submit_intent_id=after_submit_intent_id,
            ),
        )

    def check_realtime_tts_delivery(self, claim: RealtimeTtsClaim) -> None:
        self._run(
            read_only=False,
            work=lambda cursor: check_realtime_tts_delivery_in_transaction(cursor, claim),
        )

    def accept_realtime_tts_text(
        self,
        claim: RealtimeTtsClaim,
        command: RealtimeTtsTextCommand,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> RealtimeTtsTextReceipt:
        return self._run(
            read_only=False,
            work=lambda cursor: accept_realtime_tts_text_in_transaction(
                cursor,
                claim,
                command,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def begin_realtime_tts_unit(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeTtsClaim,
        unit: RealtimeTtsUnitIntent,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> RealtimeTtsUnitDispatch:
        return self._run(
            read_only=False,
            work=lambda cursor: begin_realtime_tts_unit_in_transaction(
                cursor,
                opening,
                claim,
                unit,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def append_realtime_tts_pcm(
        self,
        dispatch: RealtimeTtsUnitDispatch,
        claim: RealtimeTtsClaim,
        start_sample: int,
        sample_count: int,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> OutputIntervalWrite:
        return self._run(
            read_only=False,
            work=lambda cursor: append_realtime_tts_pcm_in_transaction(
                cursor,
                dispatch,
                claim,
                start_sample,
                sample_count,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def record_realtime_tts_unit_terminal(
        self,
        dispatch: RealtimeTtsUnitDispatch,
        terminal: RealtimeTtsUnitTerminal,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> None:
        self._run(
            read_only=False,
            work=lambda cursor: record_realtime_tts_unit_terminal_in_transaction(
                cursor,
                dispatch,
                terminal,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def list_realtime_tts_retirement_candidates(
        self,
        target: RealtimeTtsExecutionTarget,
        *,
        limit: int,
        after: tuple[str, int] | None,
    ) -> tuple[RealtimeTtsRetirementCandidate, ...]:
        return self._run(
            read_only=True,
            work=lambda cursor: list_realtime_tts_retirement_candidates_in_transaction(
                cursor, target, limit=limit, after=after
            ),
        )

    def complete_realtime_tts_delivery(
        self,
        claim: RealtimeTtsClaim,
        *,
        text_seq: int,
        end_sample: int,
        gateway_id: str,
        host_node_id: str,
    ) -> None:
        self._run(
            read_only=False,
            work=lambda cursor: complete_realtime_tts_delivery_in_transaction(
                cursor,
                claim,
                text_seq=text_seq,
                end_sample=end_sample,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def record_realtime_tts_retirement(
        self, candidate: RealtimeTtsRetirementCandidate, target: RealtimeTtsExecutionTarget
    ) -> None:
        self._run(
            read_only=False,
            work=lambda cursor: record_realtime_tts_retirement_in_transaction(
                cursor, candidate, target, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def finalize_realtime_asr(
        self, submit_intent_id: str, *, gateway_id: str, host_node_id: str
    ) -> SubmissionIntent | None:
        """Close the fenced stage only after proving its original native sends settled."""
        return self._run(
            read_only=False,
            work=lambda cursor: finalize_realtime_asr_in_transaction(
                cursor,
                submit_intent_id,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def finalize_realtime_tts(
        self, submit_intent_id: str, *, gateway_id: str, host_node_id: str
    ) -> SubmissionIntent | None:
        return self._run(
            read_only=False,
            work=lambda cursor: finalize_realtime_tts_in_transaction(
                cursor,
                submit_intent_id,
                gateway_id=gateway_id,
                host_node_id=host_node_id,
                clock=cast(_DeadlineCursor, cursor).clock,
            ),
        )

    def record_execution_observation(self, request: RecordExecutionObservation) -> SubmissionIntent:
        return self._run(
            read_only=False,
            work=lambda cursor: record_execution_observation_in_transaction(
                cursor, request, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def append_interval(self, record: OutputIntervalRecord) -> OutputIntervalWrite:
        try:
            return self._run(
                read_only=False,
                work=lambda cursor: append_interval_in_transaction(
                    cursor, record, clock=cast(_DeadlineCursor, cursor).clock
                ),
            )
        except SubmissionIntentExistsError as error:
            raise OutputIntervalConflictError(
                "interval identity already has a durable fact"
            ) from error

    def query_output_interval(self, interval_id: str) -> OutputIntervalRecord | None:
        return self._run(
            read_only=True,
            work=lambda cursor: read_output_interval(cursor, interval_id),
        )

    def record_stop(self, request: RecordStop) -> SubmissionIntent:
        try:
            return self._run(
                read_only=False,
                work=lambda cursor: record_stop_in_transaction(
                    cursor, request, clock=cast(_DeadlineCursor, cursor).clock
                ),
            )
        except SubmissionIntentExistsError as error:
            raise StopEvidenceConflictError("stop evidence identity is already used") from error

    def redact_execution_command(
        self, permit: AuthorizedCommandRedaction
    ) -> CommandRedactionResult:
        return self._run(
            read_only=False,
            work=lambda cursor: redact_execution_command_in_transaction(
                cursor,
                permit,
                clock=cast(_DeadlineCursor, cursor).clock,
                read_realtime_pin=has_realtime_submit_pin
                if self._enforce_binding_barrier
                else None,
            ),
        )

    def seal_barrier(self, fence: IngressFence) -> BarrierSnapshot:
        return self._run(
            read_only=False,
            work=lambda cursor: seal_barrier_in_transaction(
                cursor, fence, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def get_barrier(self, gateway_id: str, pool_id: str) -> BarrierSnapshot | None:
        return self._run(
            read_only=True,
            work=lambda cursor: read_barrier(
                cursor, gateway_id, pool_id, clock=cast(_DeadlineCursor, cursor).clock
            ),
        )

    def read_instance_identity(
        self, instance_id: str, instance_generation: int
    ) -> InstanceIdentity | None:
        return self._run(
            read_only=True,
            work=lambda cursor: read_instance_identity_row(
                cursor, instance_id, instance_generation
            ),
        )

    def read_drain_inventory(self, identity: InstanceIdentity) -> DrainInventory:
        return self._run(
            read_only=True,
            work=lambda cursor: read_drain_inventory_rows(cursor, identity),
        )

    def read_reclaim_record(self, identity: InstanceIdentity) -> ReclaimRecord | None:
        return self._run(
            read_only=True,
            work=lambda cursor: read_reclaim_record_row(cursor, identity),
        )

    def _run(self, *, read_only: bool, work: Callable[[SubmitCursor], _Result]) -> _Result:
        deadline = time.monotonic() + self._deadline_seconds
        exhausted: SubmissionStoreError | None = None
        for attempt in range(self._max_attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                with self._pool.connection(timeout=remaining) as connection:
                    if time.monotonic() >= deadline:
                        raise _BudgetExpiredError
                    if read_only:
                        connection.execute("SET TRANSACTION READ ONLY")
                    with connection.cursor() as raw:
                        cursor = _DeadlineCursor(cast(SubmitCursor, raw), deadline)
                        result = work(cursor)
                        if time.monotonic() >= deadline:
                            raise _BudgetExpiredError
                return result  # Commit acknowledgment was received.
            except psycopg.errors.UniqueViolation as error:
                # The submit identity, or its lease, already owns a durable intent. Never
                # return it as if this call had created it: the caller queries instead.
                raise SubmissionIntentExistsError(
                    "the submit identity or its lease already has a durable intent"
                ) from error
            except psycopg.errors.DeadlockDetected, psycopg.errors.SerializationFailure:
                # Confirmed abort only; no connection or transaction is held here.
                delay = min(random.uniform(0.001, 0.01), max(0.0, deadline - time.monotonic()))
                if delay and attempt + 1 < self._max_attempts:
                    time.sleep(delay)
            except PoolClosed, PoolTimeout, TooManyRequests, _BudgetExpiredError:
                exhausted = SubmissionStoreUnavailableError(
                    "the control database gave no bounded connection before the budget ran out"
                )
                break
            except (psycopg.OperationalError, psycopg.InterfaceError) as error:
                raise SubmissionOutcomeUnknownError(
                    "the submit transaction cannot prove whether it committed"
                ) from error
            except psycopg.Error as error:
                raise SubmissionStoreError(
                    f"the submit transaction failed: {type(error).__name__}"
                ) from error
        raise exhausted or SubmissionStoreUnavailableError(
            "the submit transaction used its retry budget without committing"
        )
