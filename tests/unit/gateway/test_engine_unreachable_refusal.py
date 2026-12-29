"""A settled "engine is unreachable" fact refuses before anything is sent.

The reachability fact is an observation, so it may only close a submission when it
is *settled and negative*: the gateway proved, about its own configured endpoint,
that nothing answers. The cases pin the three-way distinction the discipline
requires -- negative fact refuses, positive fact dispatches, absent fact
(``None``) is not a refusal -- and that a refusal holds no capacity and needs no
reconciliation.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from speechnexus_gateway.application.engine_reachability import EngineReachability
from speechnexus_gateway.application.submit_execution import SubmitExecutionService
from speechnexus_gateway.domain.submission import (
    UNSENT_EXECUTION_ERROR_CODES,
    CleanupState,
    ExecutionErrorCode,
    ExecutionState,
    execution_terminal_shape,
)
from tests.fake.execution import InMemorySubmissionLedger, ScriptedEngine, fake_ingress
from tests.fake.execution_command import original_request

NOW = datetime.now(UTC)


def _fact(*, reachable: bool) -> EngineReachability:
    return EngineReachability(
        reachable=reachable,
        address="127.0.0.1",
        port=18190,
        observed_at_us=1_796_000_000_000_000,
        consecutive_failures=3 if not reachable else 0,
        instance_id="instance-asr-1",
        instance_generation=11,
        gateway_id="gateway-megacube-1",
        host_node_id="node-megacube-1",
        last_error=None if reachable else "ConnectError",
    )


def _service(engine: ScriptedEngine, fact: EngineReachability | None) -> SubmitExecutionService:
    return SubmitExecutionService(
        ingress=fake_ingress(node_id="node-input", gateway_id="gateway-input"),
        ledger=InMemorySubmissionLedger(now=lambda: NOW),
        dispatch=engine,
        observation=ScriptedEngine(now=lambda: NOW),
        reachability=lambda: fact,
        now=lambda: NOW,
    )


def test_settled_unreachable_fact_refuses_without_sending() -> None:
    engine = ScriptedEngine(now=lambda: NOW)
    outcome = _service(engine, _fact(reachable=False)).submit(original_request())

    assert engine.dispatch_count == 0 and not engine.dispatched
    intent = outcome.intent
    assert intent.execution_state is ExecutionState.FAILED
    assert intent.cleanup_state is CleanupState.NOT_REQUIRED
    assert intent.error_code is ExecutionErrorCode.ENGINE_UNREACHABLE
    assert intent.dispatched_at is None and intent.engine_request_id is None
    shape = execution_terminal_shape(ExecutionErrorCode.ENGINE_UNREACHABLE)
    assert (shape.possibly_dispatched, shape.holds_capacity, shape.needs_coordination) == (
        False,
        False,
        False,
    )
    assert ExecutionErrorCode.ENGINE_UNREACHABLE in UNSENT_EXECUTION_ERROR_CODES
    assert not outcome.idempotent_replay


def test_reachable_fact_dispatches_normally() -> None:
    engine = ScriptedEngine(now=lambda: NOW)
    outcome = _service(engine, _fact(reachable=True)).submit(original_request())

    assert engine.dispatch_count == 1
    assert outcome.intent.execution_state is ExecutionState.EXECUTING
    assert outcome.intent.error_code is None


def test_absent_fact_is_not_a_refusal() -> None:
    """Unknown is not a negative fact: only the real call may close the execution."""

    engine = ScriptedEngine(now=lambda: NOW)
    outcome = _service(engine, None).submit(original_request())

    assert engine.dispatch_count == 1
    assert outcome.intent.execution_state is ExecutionState.EXECUTING


def test_a_cold_monitor_also_dispatches() -> None:
    engine = ScriptedEngine(now=lambda: NOW)
    service = SubmitExecutionService(
        ingress=fake_ingress(node_id="node-input", gateway_id="gateway-input"),
        ledger=InMemorySubmissionLedger(now=lambda: NOW),
        dispatch=engine,
        observation=ScriptedEngine(now=lambda: NOW),
        now=lambda: NOW,
    )
    assert service.submit(original_request()).intent.execution_state is ExecutionState.EXECUTING
    assert engine.dispatch_count == 1


@pytest.mark.parametrize("reachable", [True, False])
def test_replay_never_redispatch(reachable: bool) -> None:
    engine = ScriptedEngine(now=lambda: NOW)
    service = _service(engine, _fact(reachable=reachable))
    request = original_request()

    first = service.submit(request)
    replay = service.submit(request)

    assert replay.idempotent_replay
    if reachable:
        assert engine.dispatch_count == 1
        assert first.intent.execution_state is ExecutionState.EXECUTING
    else:
        # A refused submission is durable too: the replay returns the same
        # `failed` fact instead of trying the engine a second time.
        assert engine.dispatch_count == 0
        assert replay.intent.error_code is ExecutionErrorCode.ENGINE_UNREACHABLE
        assert replay.intent.execution_state is ExecutionState.FAILED
