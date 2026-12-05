"""Fair, bounded passes over the deployment's durable closing sessions."""

from dataclasses import dataclass
from typing import Literal, Protocol

from speechnexus_backend.speech.application.lease_reconciliation import MAX_SWEEP
from speechnexus_backend.speech.application.leases import LeaseTransactions
from speechnexus_backend.speech.domain.realtime_sessions import (
    RealtimeAbortTarget,
    RealtimeSession,
    SessionNotFoundError,
    SessionUnavailableError,
)
from speechnexus_backend.speech.domain.runtime_intents import identifier

type CleanupDecision = Literal["settled", "pending", "unknown", "planned"]


class CleanupStore(Protocol):
    def closure_candidates(
        self, deployment_id: str, *, after_session_id: str | None, limit: int
    ) -> tuple[str, ...]: ...

    def reconcile_closure(
        self, deployment_id: str, session_id: str, releases: LeaseTransactions
    ) -> RealtimeSession: ...

    def abort_targets(
        self, deployment_id: str, session_id: str, *, gateway_id: str, host_node_id: str
    ) -> tuple[RealtimeAbortTarget, ...]: ...


class RealtimeAbortGateway(Protocol):
    gateway_id: str
    host_node_id: str

    def request_abort(self, targets: tuple[RealtimeAbortTarget, ...]) -> bool: ...


@dataclass(frozen=True, slots=True)
class CleanupSweep:
    session_id: str
    decision: CleanupDecision


class RealtimeSessionCleanup:
    def __init__(
        self,
        store: CleanupStore,
        releases: LeaseTransactions,
        *,
        deployment_id: str,
        abort_gateways: tuple[RealtimeAbortGateway, ...] = (),
    ) -> None:
        self._store = store
        self._releases = releases
        self._abort_gateways = abort_gateways
        identifier(deployment_id)
        self._deployment_id = deployment_id
        self._after: str | None = None

    def run_once(self, *, limit: int, dry_run: bool = False) -> tuple[CleanupSweep, ...]:
        if type(limit) is not int or not 1 <= limit <= MAX_SWEEP:
            raise ValueError("Realtime cleanup requires a bounded pass")
        candidates = self._store.closure_candidates(
            self._deployment_id, after_session_id=self._after, limit=limit
        )
        if not candidates and self._after is not None:
            candidates = self._store.closure_candidates(
                self._deployment_id, after_session_id=None, limit=limit
            )
        # Waiting for stop proof never pins the cursor to the first page.
        # The cursor is only scheduling state. The ledger survives a restart.
        self._after = candidates[-1] if len(candidates) == limit else None
        if dry_run:
            return tuple(CleanupSweep(session_id, "planned") for session_id in candidates)
        return tuple(self._advance(session_id) for session_id in candidates)

    def run_session(self, session_id: str) -> CleanupSweep:
        """Reconcile only the original session within this cleanup deployment."""
        identifier(session_id)
        return self._advance(session_id)

    def _advance(self, session_id: str) -> CleanupSweep:
        try:
            result = self._store.reconcile_closure(self._deployment_id, session_id, self._releases)
        except SessionNotFoundError, SessionUnavailableError:
            return CleanupSweep(session_id, "unknown")
        pending = result.status == "draining" or result.tts_cancellation_state == "pending"
        if pending and not self._request_aborts(session_id):
            return CleanupSweep(session_id, "unknown")
        if result.status == "closed" and result.cleanup_complete:
            return CleanupSweep(session_id, "settled")
        if result.tts_cancellation_state == "complete" and not pending:
            return CleanupSweep(session_id, "settled")
        return CleanupSweep(session_id, "pending" if pending else "unknown")

    def _request_aborts(self, session_id: str) -> bool:
        known = True
        for gateway in self._abort_gateways:
            try:
                targets = self._store.abort_targets(
                    self._deployment_id,
                    session_id,
                    gateway_id=gateway.gateway_id,
                    host_node_id=gateway.host_node_id,
                )
                if targets and not gateway.request_abort(targets):
                    known = False
            except SessionNotFoundError, SessionUnavailableError:
                known = False
        return known
