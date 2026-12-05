"""Recover closed realtime TTS stages from original persisted authority."""

import asyncio
from collections.abc import Callable
from typing import Protocol

from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_closure import (
    FinalizeRealtimeStage,
    ListClosingRealtimeStages,
    RealtimeClosureSweep,
)
from speechnexus_gateway.application.realtime_tts_units import RealtimeTtsRetirementCandidate
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget


class RealtimeTtsClosureLedger(Protocol):
    @property
    def list_closing_realtime_tts(self) -> ListClosingRealtimeStages: ...

    @property
    def finalize_realtime_tts(self) -> FinalizeRealtimeStage: ...


class RealtimeTtsClosureService(RealtimeClosureSweep):
    def __init__(
        self,
        *,
        ingress: GatewayIngress,
        ledger: RealtimeTtsClosureLedger,
        termination_recovery: ExecutionRecoveryService | None = None,
    ) -> None:
        super().__init__(
            ingress=ingress,
            list_closing=ledger.list_closing_realtime_tts,
            finalize=ledger.finalize_realtime_tts,
            termination_recovery=termination_recovery,
        )


class RealtimeTtsRetirementLedger(Protocol):
    def list_realtime_tts_retirement_candidates(
        self,
        target: RealtimeTtsExecutionTarget,
        *,
        limit: int,
        after: tuple[str, int] | None,
    ) -> tuple[RealtimeTtsRetirementCandidate, ...]: ...

    def record_realtime_tts_retirement(
        self, candidate: RealtimeTtsRetirementCandidate, target: RealtimeTtsExecutionTarget
    ) -> None: ...


class ObserveRetirement(Protocol):
    async def __call__(
        self, request_id: str, *, target: RealtimeTtsExecutionTarget
    ) -> bool | None: ...


class RealtimeTtsRetirementService:
    """Collect durable proof before the engine's recent observations can expire."""

    def __init__(
        self,
        *,
        ingress: GatewayIngress,
        ledger: RealtimeTtsRetirementLedger,
        target: RealtimeTtsExecutionTarget,
        observe: ObserveRetirement,
    ) -> None:
        if (target.host_node_id, target.gateway_id) != (ingress.node_id, ingress.gateway_id):
            raise ValueError("realtime TTS retirement target belongs to another Gateway")
        self._ingress = ingress
        self._ledger = ledger
        self._target = target
        self._observe = observe
        self._after: tuple[str, int] | None = None

    def sweep(self, *, limit: int = 50, should_stop: Callable[[], bool] = lambda: False) -> int:
        if should_stop():
            return 0
        with self._ingress.recovery_hold():
            candidates = self._ledger.list_realtime_tts_retirement_candidates(
                self._target, limit=limit, after=self._after
            )
            if not candidates:
                self._after = None
                return 0
            return asyncio.run(self._record_retired(candidates, should_stop))

    async def _record_retired(
        self,
        candidates: tuple[RealtimeTtsRetirementCandidate, ...],
        should_stop: Callable[[], bool],
    ) -> int:
        recorded = 0
        for candidate in candidates:
            if should_stop():
                break
            self._after = candidate.key
            if await self._observe(candidate.request_id, target=self._target) is True:
                self._ledger.record_realtime_tts_retirement(candidate, self._target)
                recorded += 1
        return recorded
