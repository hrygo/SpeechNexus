"""Reconcile durable realtime ASR closure without relying on a live socket."""

from typing import Protocol

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_closure import (
    FinalizeRealtimeStage,
    ListClosingRealtimeStages,
    RealtimeClosureSweep,
)
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService


class RealtimeAsrClosureLedger(Protocol):
    @property
    def list_closing_realtime_asr(self) -> ListClosingRealtimeStages: ...

    @property
    def finalize_realtime_asr(self) -> FinalizeRealtimeStage: ...


class RealtimeAsrClosureService(RealtimeClosureSweep):
    def __init__(
        self,
        *,
        ingress: GatewayIngress,
        ledger: RealtimeAsrClosureLedger,
        termination_recovery: ExecutionRecoveryService | None = None,
    ) -> None:
        super().__init__(
            ingress=ingress,
            list_closing=ledger.list_closing_realtime_asr,
            finalize=ledger.finalize_realtime_asr,
            termination_recovery=termination_recovery,
        )
