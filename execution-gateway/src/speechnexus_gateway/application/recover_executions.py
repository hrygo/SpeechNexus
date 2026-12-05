"""Bounded recovery of uncertain executions; capacity stays held until proven released.

One pass enumerates the executions this gateway and node already hold as unknown, adopts
whatever the engine reports for the identity the gateway issued, and closes an execution
only when a trusted producer reports that the whole instance generation terminated and its
resources were released. Nothing else closes it: a missing answer, a status, a timeout or
a transport failure keeps the execution quarantined and holding its capacity. The sweep
never writes a budget, never dispatches, and never fabricates stop evidence.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from threading import Lock

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.domain.ports import (
    ExecutionRecoveryQuery,
    ExecutionSweepLedger,
    InstanceTerminationEvidencePort,
)
from speechnexus_gateway.domain.recovery import whole_instance_stop_evidence
from speechnexus_gateway.domain.submission import (
    ExecutionCleanupPendingError,
    ExecutionState,
    InvalidExecutionRequestError,
    RecordStop,
    StopEvidenceConflictError,
    SubmissionIntent,
)

#: The frozen upper bound of one pass: a sweep is a bounded read, not a full table walk.
MAX_SWEEP_LIMIT = 500


@dataclass(frozen=True, slots=True)
class RecoverySweepReport:
    """Exclusive outcomes: left unknown state, verified closure, or still unknown.

    A version change alone is not an observation: generated usage can change the
    version while the execution remains unknown. A closure includes an accepted
    identical stop replay after a race. Every examined row counts once.
    """

    examined: int
    observed: int
    closed: int
    still_unknown: int

    def __post_init__(self) -> None:
        for name in ("examined", "observed", "closed", "still_unknown"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 0:
                raise ValueError("a recovery report counts nonnegative whole numbers")
        if self.observed + self.closed + self.still_unknown != self.examined:
            raise ValueError("every examined execution is observed, closed or still unknown")


class ExecutionRecoveryService:
    """Owns the recovery pass; the Scheduler still owns every budget decision."""

    def __init__(
        self,
        *,
        ingress: GatewayIngress,
        ledger: ExecutionSweepLedger,
        submissions: ExecutionRecoveryQuery,
        terminations: InstanceTerminationEvidencePort,
    ) -> None:
        self._ingress = ingress
        self._ledger = ledger
        self._submissions = submissions
        self._terminations = terminations
        self._after_submit_intent_id: str | None = None
        self._scan_lock = Lock()

    def sweep(
        self, *, limit: int = 50, should_stop: Callable[[], bool] = lambda: False
    ) -> RecoverySweepReport:
        """Visit one ID page; an empty page wraps the next pass to the beginning.

        Retain this service across passes. The cursor is process-local scheduling
        state, never an execution fact or release permission. Restart begins at the
        first page; concurrent passes are rejected without queuing.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_SWEEP_LIMIT:
            raise InvalidExecutionRequestError(
                f"a recovery sweep reads between 1 and {MAX_SWEEP_LIMIT} executions"
            )
        if not self._scan_lock.acquire(blocking=False):
            raise RuntimeError("a recovery sweep is already running")
        try:
            return self._sweep(limit, should_stop)
        finally:
            self._scan_lock.release()

    def _sweep(self, limit: int, should_stop: Callable[[], bool]) -> RecoverySweepReport:
        if should_stop():
            return RecoverySweepReport(0, 0, 0, 0)
        self._ingress.check_ownership()
        examined = observed = closed = still_unknown = 0
        candidates = self._ledger.list_quarantined(
            gateway_id=self._ingress.gateway_id,
            host_node_id=self._ingress.node_id,
            limit=limit,
            after_submit_intent_id=self._after_submit_intent_id,
        )
        if not candidates:
            self._after_submit_intent_id = None
        for candidate in candidates:
            if should_stop():
                break
            # A failed observation/stop must not pin every later ID forever.
            # Advance only local visit order, never updated_at or durable state.
            self._after_submit_intent_id = candidate.identity.submit_intent_id
            examined += 1
            # One reconciliation rule for every path that adopts an engine fact.
            current = self._submissions.query(candidate.identity.submit_intent_id) or candidate
            if current.execution_state is not ExecutionState.UNKNOWN_QUARANTINED:
                observed += 1
                continue
            if self.reconcile_termination(current):
                closed += 1
            else:
                still_unknown += 1
        return RecoverySweepReport(
            examined=examined, observed=observed, closed=closed, still_unknown=still_unknown
        )

    def reconcile_termination(self, intent: SubmissionIntent) -> bool:
        """Adopt the trusted generation's stop without first changing a live execution."""
        identity = intent.identity
        if (identity.gateway_id, identity.host_node_id) != (
            self._ingress.gateway_id,
            self._ingress.node_id,
        ):
            raise InvalidExecutionRequestError("execution belongs to another gateway or node")
        if (
            intent.dispatched_at is None
            and intent.execution_state is not ExecutionState.UNKNOWN_QUARANTINED
        ):
            return False
        stop = whole_instance_stop_evidence(intent, self._terminations.termination_evidence(intent))
        if stop is None:
            return False
        try:
            self._ledger.record_stop(RecordStop(stop, ExecutionState.ABORTED))
        except ExecutionCleanupPendingError, StopEvidenceConflictError:
            current = self._ledger.get(identity.submit_intent_id)
            if (
                current is None
                or current.identity != identity
                or current.request_digest != intent.request_digest
                or not current.execution_state.is_terminal
            ):
                raise
        return True
