"""One bounded recovery pass over a Gateway's original realtime stages."""

from collections.abc import Callable
from threading import Lock
from typing import Protocol

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.recover_executions import (
    MAX_SWEEP_LIMIT,
    ExecutionRecoveryService,
)
from speechnexus_gateway.domain.submission import SubmissionIntent


class ListClosingRealtimeStages(Protocol):
    def __call__(
        self,
        *,
        gateway_id: str,
        host_node_id: str,
        limit: int,
        after_submit_intent_id: str | None = None,
    ) -> tuple[str, ...]: ...


class FinalizeRealtimeStage(Protocol):
    def __call__(
        self, submit_intent_id: str, *, gateway_id: str, host_node_id: str
    ) -> SubmissionIntent | None: ...


class RealtimeClosureSweep:
    def __init__(
        self,
        *,
        ingress: GatewayIngress,
        list_closing: ListClosingRealtimeStages,
        finalize: FinalizeRealtimeStage,
        termination_recovery: ExecutionRecoveryService | None,
    ) -> None:
        self._ingress = ingress
        self._list_closing = list_closing
        self._finalize = finalize
        self._termination_recovery = termination_recovery
        self._after_submit_intent_id: str | None = None
        self._scan_lock = Lock()

    def sweep(self, *, limit: int = 50, should_stop: Callable[[], bool] = lambda: False) -> int:
        if type(limit) is not int or not 1 <= limit <= MAX_SWEEP_LIMIT:
            raise ValueError("realtime closure recovery requires a bounded page")
        if not self._scan_lock.acquire(blocking=False):
            raise RuntimeError("a realtime closure recovery sweep is already running")
        try:
            with self._ingress.recovery_hold():
                return self._sweep(limit, should_stop)
        finally:
            self._scan_lock.release()

    def _sweep(self, limit: int, should_stop: Callable[[], bool]) -> int:
        if should_stop():
            return 0
        gateway_id, host_node_id = self._ingress.gateway_id, self._ingress.node_id
        candidates = self._list_closing(
            gateway_id=gateway_id,
            host_node_id=host_node_id,
            limit=limit,
            after_submit_intent_id=self._after_submit_intent_id,
        )
        if not candidates:
            self._after_submit_intent_id = None
        examined = 0
        for submit_intent_id in candidates:
            if should_stop():
                break
            # Even a failed observation must let the next pass reach later identities.
            self._after_submit_intent_id = submit_intent_id
            examined += 1
            current = self._finalize(
                submit_intent_id, gateway_id=gateway_id, host_node_id=host_node_id
            )
            if (
                self._termination_recovery is not None
                and not should_stop()
                and current is not None
                and not current.execution_state.is_terminal
            ):
                self._termination_recovery.reconcile_termination(current)
        return examined
