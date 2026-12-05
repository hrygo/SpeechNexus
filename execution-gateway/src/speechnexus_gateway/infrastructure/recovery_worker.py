"""One process-local periodic driver; all execution facts remain in the original ledger."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from threading import Event, Thread
from time import monotonic
from typing import Protocol

from speechnexus_gateway.application.dispatch_metrics import DispatchOutcomeCounters
from speechnexus_gateway.application.realtime_asr_closure import RealtimeAsrClosureService
from speechnexus_gateway.application.realtime_tts_closure import (
    RealtimeTtsClosureService,
    RealtimeTtsRetirementService,
)
from speechnexus_gateway.application.recover_aborts import AbortRecoveryService
from speechnexus_gateway.application.recover_executions import (
    MAX_SWEEP_LIMIT,
    ExecutionRecoveryService,
)

_LOGGER = logging.getLogger(__name__)


class _RecoveryPass(Protocol):
    def sweep(self, *, limit: int, should_stop: Callable[[], bool]) -> object: ...


class RecoveryWorker:
    """Finish the current bounded call, join, then let the composition root close resources."""

    def __init__(
        self,
        service: ExecutionRecoveryService | None,
        *,
        realtime_asr: RealtimeAsrClosureService | None = None,
        realtime_tts: RealtimeTtsClosureService | None = None,
        interval_seconds: float,
        batch_size: int,
        pass_budget_seconds: float,
    ) -> None:
        if (
            not math.isfinite(interval_seconds)
            or interval_seconds <= 0
            or not math.isfinite(pass_budget_seconds)
            or pass_budget_seconds <= 0
            or type(batch_size) is not int
            or not 1 <= batch_size <= MAX_SWEEP_LIMIT
        ):
            raise ValueError("recovery requires bounded passes and intervals")
        if service is None and realtime_asr is None and realtime_tts is None:
            raise ValueError("recovery requires at least one service")
        self._service = service
        self._realtime_asr = realtime_asr
        self._realtime_tts = realtime_tts
        self._interval = interval_seconds
        self._batch_size = batch_size
        self._budget = pass_budget_seconds
        self._stop = Event()
        self._thread = Thread(target=self._run, name="gateway-recovery", daemon=False)
        self._abort_service: AbortRecoveryService | None = None
        self._tts_retirement: RealtimeTtsRetirementService | None = None

    def configure_abort(self, service: AbortRecoveryService) -> None:
        if self._thread.ident is not None:
            raise RuntimeError("cannot change a running recovery worker")
        self._abort_service = service

    def configure_tts_retirement(self, service: RealtimeTtsRetirementService) -> None:
        if self._thread.ident is not None:
            raise RuntimeError("cannot change a running recovery worker")
        self._tts_retirement = service

    @property
    def running(self) -> bool:
        return self._thread.is_alive() and not self._stop.is_set()

    def start(self) -> None:
        if self._stop.is_set():
            raise RuntimeError("a closed recovery worker cannot start")
        self._thread.start()

    def request_stop(self) -> None:
        self._stop.set()

    def close(self) -> None:
        self.request_stop()
        if self._thread.ident is not None:
            # No timeout: returning while a writer is live would violate ownership.
            self._thread.join()

    def _run(self) -> None:
        candidates: tuple[tuple[_RecoveryPass | None, str], ...] = (
            (self._abort_service, "abort"),
            (self._realtime_asr, "realtime ASR closure"),
            (self._tts_retirement, "realtime TTS retirement"),
            (self._realtime_tts, "realtime TTS closure"),
            (self._service, "gateway"),
        )
        passes = [(service, name) for service, name in candidates if service is not None]
        first = 0
        while not self._stop.is_set():
            deadline = monotonic() + self._budget

            def should_stop(deadline: float = deadline) -> bool:
                return self._stop.is_set() or monotonic() >= deadline

            for service, name in passes[first:] + passes[:first]:
                if should_stop():
                    break
                try:
                    service.sweep(limit=self._batch_size, should_stop=should_stop)
                except Exception:
                    # Never log deployment addresses, credentials or exception text.
                    _LOGGER.warning("%s recovery pass failed; unresolved work remains held", name)
            self._log_dispatch_outcomes()
            # Rotate the first pass so a busy path cannot spend every cycle's budget.
            first = (first + 1) % len(passes)
            if self._stop.wait(self._interval):
                break

    def _log_dispatch_outcomes(self) -> None:
        if self._abort_service is not None:
            log_dispatch_outcome_change(self._abort_service.dispatch_outcome_counts)


def log_dispatch_outcome_change(counters: DispatchOutcomeCounters) -> None:
    """Emit the bounded outcome counts only when they moved since the last call.

    This is the gateway's metrics outlet: one line per pass with the outcome names as
    labels, never an execution, attempt or engine identity. The durable
    ``dispatch_outcome``/``dispatch_attempts`` columns stay the authoritative facts,
    and the gateway serves no scrape endpoint.
    """
    counts = counters.take_change()
    if counts is None:
        return
    _LOGGER.info(
        "abort dispatch outcomes since the last pass: %s",
        " ".join(f"{name}={count}" for name, count in counts.items()),
    )
