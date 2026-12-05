"""Real periodic thread over the native recovery service; no database or model."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from speechnexus_gateway.app import _ControlReadinessProbe, create_app
from speechnexus_gateway.application.barrier_control import GatewayBarrierService
from speechnexus_gateway.application.dispatch_metrics import DispatchOutcomeCounters
from speechnexus_gateway.application.instance_drain import InstanceDrainService
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.realtime_stream_preparation import RealtimeStreamPreparation
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.domain.recovery import InstanceTerminationEvidence
from speechnexus_gateway.domain.submission import ExecutionState, SubmissionIntent
from speechnexus_gateway.infrastructure.reader_authority import ExecutionReaderTarget
from speechnexus_gateway.infrastructure.recovery_worker import RecoveryWorker
from tests.fake.execution import fake_ingress
from tests.unit.gateway.test_abort_receive_order import ObservableLedger
from tests.unit.gateway.test_barrier_http import TOKEN, settings_for
from tests.unit.gateway.test_execution_recovery_sweep import (
    ScriptedTerminations,
    SpyLedger,
    identity_for,
    quarantined,
    termination_evidence,
)
from tests.unit.gateway.test_realtime_stream_preparation import request_for
from tests.unit.gateway.test_recovery_configuration import configured
from tests.unit.gateway.test_submit_execution import NOW


class WaitingSource:
    def __init__(self, *, fail_first: bool = False) -> None:
        self.entered, self.release, self.next_entered = Event(), Event(), Event()
        self.calls: list[str] = []
        self.fail_first = fail_first

    def termination_evidence(self, intent: SubmissionIntent) -> InstanceTerminationEvidence | None:
        self.calls.append(intent.identity.submit_intent_id)
        if len(self.calls) == 1:
            self.entered.set()
            assert self.release.wait(3), "the test must release its blocked source"
            if self.fail_first:
                raise ValueError("private-sensitive-credential")
        else:
            self.next_entered.set()
        return termination_evidence()


def service_for(
    ledger: SpyLedger, source: WaitingSource | ScriptedTerminations
) -> ExecutionRecoveryService:
    ingress = fake_ingress(node_id="node-1", gateway_id="gateway-1")
    return ExecutionRecoveryService(
        ingress=ingress,
        ledger=ledger,
        submissions=ExecutionQueryService(ingress=ingress, ledger=ledger),
        terminations=source,
    )


def test_stop_hook_does_not_visit_or_advance_unexamined_rows() -> None:
    ledger = SpyLedger()
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-a"))
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-b"))
    source = ScriptedTerminations()
    recovery = service_for(ledger, source)
    assert recovery.sweep(should_stop=lambda: True).examined == 0
    assert not source.calls
    report = recovery.sweep(should_stop=lambda: len(source.calls) == 1)
    assert report.examined == report.still_unknown == 1
    assert source.calls == ["intent-a"]
    assert recovery.sweep().examined == 1
    assert source.calls == ["intent-a", "intent-b"]


def test_close_joins_current_call_and_stops_before_the_next_row() -> None:
    ledger = SpyLedger()
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-a"))
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-b"))
    source = WaitingSource()
    worker = RecoveryWorker(
        service_for(ledger, source), interval_seconds=3600, batch_size=2, pass_budget_seconds=10
    )
    worker.start()
    try:
        assert source.entered.wait(2) and bool(worker.running)
        with ThreadPoolExecutor(max_workers=1) as threads:
            closing = threads.submit(worker.close)
            deadline = monotonic() + 2
            while worker.running and monotonic() < deadline:
                Event().wait(0.001)
            assert not worker.running
            assert not closing.done()
            source.release.set()
            closing.result(2)
        assert not worker.running and source.calls == ["intent-a"]
        assert ledger.get("intent-a").execution_state is ExecutionState.ABORTED
        assert ledger.get("intent-b").execution_state is ExecutionState.UNKNOWN_QUARANTINED
        worker.close()
        with pytest.raises(RuntimeError, match="closed recovery worker"):
            worker.start()
    finally:
        source.release.set()
        worker.close()


def test_failed_pass_automatically_visits_next_page_without_sensitive_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ledger = SpyLedger()
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-a"))
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-b"))
    source = WaitingSource(fail_first=True)
    worker = RecoveryWorker(
        service_for(ledger, source), interval_seconds=0.01, batch_size=1, pass_budget_seconds=1
    )
    worker.start()
    try:
        assert source.entered.wait(2)
        source.release.set()
        assert source.next_entered.wait(2)
    finally:
        worker.close()
    assert source.calls[:2] == ["intent-a", "intent-b"]
    assert "gateway recovery pass failed" in caplog.text
    assert "private-sensitive" not in caplog.text


def test_pass_budget_finishes_active_call_but_does_not_start_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ledger = SpyLedger()
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-a"))
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-b"))
    source = WaitingSource()
    ticks = [0.0]
    expired = Event()

    def clock() -> float:
        if ticks[0] >= 2:
            expired.set()
        return ticks[0]

    monkeypatch.setattr("speechnexus_gateway.infrastructure.recovery_worker.monotonic", clock)
    worker = RecoveryWorker(
        service_for(ledger, source), interval_seconds=3600, batch_size=2, pass_budget_seconds=1
    )
    worker.start()
    try:
        assert source.entered.wait(2)
        ticks[0] = 2
        source.release.set()
        assert expired.wait(2)  # The pass itself checks the deadline before close is called.
        # close joins the active call; no timeout/cancellation may fabricate its outcome.
        worker.close()
        assert source.calls == ["intent-a"]
        assert ledger.get("intent-a").execution_state is ExecutionState.ABORTED
        assert ledger.get("intent-b").execution_state is ExecutionState.UNKNOWN_QUARANTINED
    finally:
        source.release.set()
        worker.close()


def app_with_waiting_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FastAPI, RecoveryWorker, WaitingSource, list[str], Event]:
    ledger = SpyLedger()
    quarantined(ledger)
    source = WaitingSource()
    ingress = fake_ingress(node_id="node-1", gateway_id="gateway-1")
    queries = ExecutionQueryService(ingress=ingress, ledger=ledger)
    barrier = GatewayBarrierService(ingress=ingress, ledger=ledger)
    drain = InstanceDrainService(ingress=ingress, ledger=ledger)
    worker = RecoveryWorker(
        service_for(ledger, source), interval_seconds=3600, batch_size=1, pass_budget_seconds=10
    )
    closed: list[str] = []
    resources_closed = Event()

    def close_ownership() -> None:
        closed.append("ownership")
        resources_closed.set()

    monkeypatch.setattr(
        "speechnexus_gateway.app._build_control",
        lambda _: (
            barrier,
            queries,
            drain,
            SimpleNamespace(close=close_ownership),
            SimpleNamespace(close=lambda: closed.append("pool")),
            worker,
            ingress,
            ledger,
        ),
    )
    app = create_app(settings=configured(tmp_path, tmp_path / "unused.json"))
    return app, worker, source, closed, resources_closed


async def test_lifespan_keeps_pool_and_ownership_until_worker_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, worker, source, closed, _ = app_with_waiting_worker(tmp_path, monkeypatch)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    try:
        assert await asyncio.to_thread(source.entered.wait, 2)
        await _ControlReadinessProbe(app).check()
        shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
        assert await asyncio.to_thread(worker._stop.wait, 2)
        assert not worker.running and not shutdown.done() and not closed
        source.release.set()
        await asyncio.wait_for(shutdown, 2)
    finally:
        source.release.set()
        worker.close()
    assert closed == ["pool", "ownership"]
    assert app.state.recovery_worker is app.state.execution_query is None
    with pytest.raises(RuntimeError, match="control is not running"):
        await _ControlReadinessProbe(app).check()


async def test_cancelled_lifespan_cannot_close_resources_before_worker_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, worker, source, closed, resources_closed = app_with_waiting_worker(tmp_path, monkeypatch)
    lifespan = app.router.lifespan_context(app)
    await lifespan.__aenter__()
    try:
        assert await asyncio.to_thread(source.entered.wait, 2)
        shutdown = asyncio.create_task(lifespan.__aexit__(None, None, None))
        assert await asyncio.to_thread(worker._stop.wait, 2)
        shutdown.cancel()
        await asyncio.sleep(0)
        assert not shutdown.done() and not closed
        shutdown.cancel()  # Repeated cancellation must not abandon cleanup either.
        await asyncio.sleep(0)
        assert not shutdown.done() and not closed
        source.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(shutdown, 2)
        assert await asyncio.to_thread(resources_closed.wait, 2)
        assert closed == ["pool", "ownership"]
    finally:
        source.release.set()
        worker.close()


async def test_exceptional_lifespan_exit_joins_before_resources_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, worker, source, closed, _ = app_with_waiting_worker(tmp_path, monkeypatch)

    async def fail_inside_lifespan() -> None:
        async with app.router.lifespan_context(app):
            assert await asyncio.to_thread(source.entered.wait, 2)
            raise RuntimeError("synthetic lifecycle failure")

    shutdown = asyncio.create_task(fail_inside_lifespan())
    try:
        assert await asyncio.to_thread(worker._stop.wait, 2)
        assert not shutdown.done() and not closed
        source.release.set()
        with pytest.raises(RuntimeError, match="synthetic lifecycle failure"):
            await asyncio.wait_for(shutdown, 2)
        assert closed == ["pool", "ownership"]
        assert app.state.recovery_worker is None
    finally:
        source.release.set()
        worker.close()


@pytest.mark.parametrize("running", [None, False])
async def test_readiness_refuses_a_missing_or_dead_configured_worker(
    tmp_path: Path, running: bool | None
) -> None:
    ingress, ledger = fake_ingress(), SpyLedger()
    app = create_app(settings=configured(tmp_path, tmp_path / "unused.json"))
    app.state.barrier_control = GatewayBarrierService(ingress=ingress, ledger=ledger)
    app.state.execution_query = ExecutionQueryService(ingress=ingress, ledger=ledger)
    if running is False:
        app.state.recovery_worker = RecoveryWorker(
            service_for(ledger, ScriptedTerminations()),
            interval_seconds=1,
            batch_size=1,
            pass_budget_seconds=1,
        )
    with pytest.raises(RuntimeError, match="recovery is not running"):
        await _ControlReadinessProbe(app).check()


def test_abort_budget_exhaustion_cannot_starve_execution_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable
    from typing import cast

    from speechnexus_gateway.application.recover_aborts import AbortRecoveryService

    ledger = SpyLedger()
    quarantined(ledger, identity=identity_for(submit_intent_id="intent-a"))
    source = ScriptedTerminations()
    source.script("intent-a", termination_evidence())
    ticks = [0.0]
    visited = Event()
    original = source.termination_evidence

    def evidence(intent: SubmissionIntent) -> InstanceTerminationEvidence | None:
        visited.set()
        return original(intent)

    source.termination_evidence = evidence  # type: ignore[method-assign]
    monkeypatch.setattr(
        "speechnexus_gateway.infrastructure.recovery_worker.monotonic", lambda: ticks[0]
    )

    class ExhaustAbort:
        dispatch_outcome_counts = DispatchOutcomeCounters()

        def sweep(self, *, limit: int, should_stop: Callable[[], bool]) -> int:
            if not should_stop():
                ticks[0] += 2
            return 1

    worker = RecoveryWorker(
        service_for(ledger, source), interval_seconds=0.01, batch_size=1, pass_budget_seconds=1
    )
    worker.configure_abort(cast(AbortRecoveryService, ExhaustAbort()))
    worker.start()
    try:
        assert visited.wait(0.5), "abort repeatedly exhausted every execution recovery pass"
    finally:
        worker.close()
    assert ledger.get("intent-a").execution_state is ExecutionState.ABORTED


async def test_lifespan_connects_abort_recovery_to_runtime_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import UTC, datetime

    from speechnexus_gateway.domain.abort_intent import AbortExecutionRequest
    from speechnexus_gateway.domain.ports import AbortOutcome
    from tests.unit.gateway.test_abort_receive_order import setup_abort

    _, ledger, _, ingress, _, request = setup_abort()
    ledger.durable_abort_enabled = True
    ledger.receive_abort(request)
    called = Event()
    taken = False

    def take_due_aborts(
        *, gateway_id: str, host_node_id: str, limit: int
    ) -> list[AbortExecutionRequest]:
        nonlocal taken
        if taken:
            return []
        taken = True
        return [request]

    monkeypatch.setattr(ledger, "take_due_aborts", take_due_aborts, raising=False)
    query = ExecutionQueryService(ingress=ingress, ledger=ledger)
    worker = RecoveryWorker(
        ExecutionRecoveryService(
            ingress=ingress, ledger=ledger, submissions=query, terminations=ScriptedTerminations()
        ),
        interval_seconds=0.01,
        batch_size=1,
        pass_budget_seconds=1,
    )

    class Runtime:
        max_command_bytes = 16384
        running = True

        def open(self) -> None:
            pass

        def close(self) -> None:
            self.running = False

        def abort(
            self, intent: SubmissionIntent, *, reason: str, wait_timeout_ms: int
        ) -> AbortOutcome:
            assert intent.identity.submit_intent_id == request.submit_intent_id
            assert (reason, wait_timeout_ms) == (request.reason, request.wait_timeout_ms)
            called.set()
            return AbortOutcome(datetime.now(UTC))

    monkeypatch.setattr(
        "speechnexus_gateway.app._build_control",
        lambda _: (
            GatewayBarrierService(ingress=ingress, ledger=ledger),
            query,
            InstanceDrainService(ingress=ingress, ledger=ledger),
            SimpleNamespace(close=lambda: None),
            SimpleNamespace(close=lambda: None),
            worker,
            ingress,
            ledger,
        ),
    )
    app = create_app(
        settings=configured(tmp_path, tmp_path / "unused.json"),
        file_execution_factory=lambda *_: Runtime(),  # type: ignore[arg-type]
    )
    async with app.router.lifespan_context(app):
        assert await asyncio.to_thread(called.wait, 2)
    assert not worker.running


async def test_owned_realtime_gateway_recovers_without_file_runtime_or_controller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    finalized = Event()
    closed: list[str] = []
    request = request_for(submit_intent_id="intent-aborting")
    identity = request.identity
    endpoint = tmp_path / "realtime-asr-endpoint.json"
    endpoint.write_text(
        json.dumps(
            {
                "protocol": "vllm_api_key_v1",
                "address": "127.0.0.1",
                "port": 8000,
                "served_model": "synthetic-asr",
                "bearer_token": "a" * 64,
                "target": {
                    "host_node_id": identity.host_node_id,
                    "gateway_id": identity.gateway_id,
                    "pool_id": identity.pool_id,
                    "instance_id": identity.instance_id,
                    "instance_generation": identity.instance_generation,
                    "binding_revision_id": identity.binding_revision_id,
                },
            }
        )
    )
    endpoint.chmod(0o600)

    class ClosureLedger(ObservableLedger):
        def list_closing_realtime_asr(
            self,
            *,
            gateway_id: str,
            host_node_id: str,
            limit: int,
            after_submit_intent_id: str | None,
        ) -> tuple[str, ...]:
            assert (gateway_id, host_node_id) == ("gateway-1", "node-1")
            assert limit > 0
            return ("intent-closing",) if after_submit_intent_id is None else ()

        def finalize_realtime_asr(
            self, submit_intent_id: str, *, gateway_id: str, host_node_id: str
        ) -> SubmissionIntent | None:
            assert (gateway_id, host_node_id) == ("gateway-1", "node-1")
            if submit_intent_id == "intent-closing":
                finalized.set()
                return None
            assert self.receipt(submit_intent_id) is not None
            return self.get(submit_intent_id)

    ledger = ClosureLedger()
    for name, replacement in (
        (
            "gateway_pool",
            lambda *_, **__: SimpleNamespace(
                open=lambda: None, close=lambda: closed.append("pool")
            ),
        ),
        ("PostgresSubmissionLedger", lambda *_, **__: ledger),
        ("verify_execution_reader_authority", lambda *_: True),
        (
            "verify_execution_reader_target",
            lambda *_: ExecutionReaderTarget("1", "unused", 1, "speech", 2, UUID(int=1)),
        ),
        ("verify_abort_authority", lambda *_: True),
    ):
        monkeypatch.setattr(f"speechnexus_gateway.app.{name}", replacement)
    app = create_app(
        settings=settings_for(
            tmp_path,
            control_query_database_url=SecretStr("postgresql://reader@127.0.0.1/unused"),
            realtime_asr_endpoint_file=endpoint,
        )
    )
    original = RealtimeStreamPreparation(fake_ingress(), ledger, now=lambda: NOW).prepare(request)

    async with app.router.lifespan_context(app):
        assert app.state.file_execution_runtime is None
        assert await asyncio.to_thread(finalized.wait, 2)
        await _ControlReadinessProbe(app).check()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://gateway.invalid"
        ) as client:
            path = f"/internal/v1/executions/{identity.submit_intent_id}/abort-intents"
            payload = {
                "operation_id": identity.operation_id,
                "attempt_id": identity.attempt_id,
                "fencing_token": identity.fencing_token,
                "reason": "client_cancelled",
                "wait_timeout_ms": 1000,
            }
            rejected = await client.post(path, json=payload)
            assert rejected.status_code == 401
            assert ledger.receipt(identity.submit_intent_id) is None
            for _ in range(2):
                reply = await client.post(
                    path, json=payload, headers={"Authorization": f"Bearer {TOKEN}"}
                )
                assert reply.status_code == 200
                assert reply.json()["execution_state"] == "submitting"
            assert ledger.claims == 0
            assert ledger.get(identity.submit_intent_id) == original.intent
    assert app.state.recovery_worker is None
    assert closed == ["pool", "pool"]
