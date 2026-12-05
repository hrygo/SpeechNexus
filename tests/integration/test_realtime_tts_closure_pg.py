"""Exercise fenced TTS closure and Scheduler release with the real PostgreSQL ledgers."""

import asyncio
import time
from asyncio import StreamWriter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Any

import pytest
from tests.integration.test_coordination_foundation import Foundation
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_gateway_recovery_sweep import (
    ScriptedTerminations,
    termination_evidence_for,
)
from tests.integration.test_gateway_stop_evidence import counters
from tests.integration.test_production_leases import LeaseDatabase
from tests.integration.test_production_leases import lease_database as lease_database
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    _DEPLOYMENT,
    _MAX_OUTPUT_MS,
    _POLICY,
    _SESSION,
    _TEXT,
    _TOKEN,
    NativeRequest,
    PreparedStream,
    _claim,
    _native,
    _sse_response,
)
from tests.integration.test_realtime_tts_stream_pg import prepared as prepared
from tests.integration.test_tts_durable_pg import database as database
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm

from speechnexus_backend.speech.domain.lease_release import ReleaseLease
from speechnexus_backend.speech.domain.realtime_sessions import CancelMode, RealtimeAbortTarget
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_closure_sql import (
    read_abort_targets,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_gateway.application.abort_execution import (
    AbortExecutionRequest,
    ExecutionAbortService,
)
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.application.realtime_tts_closure import (
    RealtimeTtsClosureService,
    RealtimeTtsRetirementService,
)
from speechnexus_gateway.application.realtime_tts_units import RealtimeTtsUnitIntent
from speechnexus_gateway.application.recover_executions import ExecutionRecoveryService
from speechnexus_gateway.domain.submission import (
    CleanupState,
    ExecutionErrorCode,
    ExecutionState,
    GatewayBarrierFencedError,
    StaleSubmissionVersionError,
    StopEvidenceKind,
    SubmissionStoreError,
)
from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget, TtsCallError
from speechnexus_gateway.infrastructure.vllm_tts import VllmTtsEndpoint, VllmTtsSynthesizer
from speechnexus_portable_sql.realtime_fence import LOCK_ADMISSION_ATTEMPT

pytestmark = pytest.mark.integration

_SESSION_CLOSE_SQL = (
    "INSERT INTO speech_realtime_session_closures "
    "(deployment_id, session_id, close_mode, close_source, requested_at) "
    "VALUES (%s, %s, %s, 'cancel', %s)"
)


def _unit_intent() -> RealtimeTtsUnitIntent:
    return RealtimeTtsUnitIntent(
        0, _TEXT, "synthetic-tts", replace(_POLICY, max_audio_ms=_MAX_OUTPUT_MS)
    )


def _persist_session_close(foundation: Foundation, mode: CancelMode = "drain") -> None:
    # This fixture models the Backend-owned closure without a live public socket.
    foundation.database.query(_SESSION_CLOSE_SQL, (_DEPLOYMENT, _SESSION, mode, datetime.now(UTC)))


def _assert_and_replay_release(
    foundation: Foundation,
    lease_database: LeaseDatabase,
    release: ReleaseLease,
    before: list[dict[str, Any]],
) -> None:
    result = lease_database.port.release_lease(release)
    assert result.outcome == "committed" and result.fact is not None
    assert result.fact.lease_state == "released" and result.fact.budget_released_at_us is not None
    after = counters(foundation)
    for field in ("held_slots", "held_attempts", "held_unified_physical_memory_bytes"):
        assert [row[field] for row in after] == [row[field] - 1 for row in before]
    assert after[1]["lease_state"] == before[1]["lease_state"]
    assert after[1]["version"] == before[1]["version"]
    assert lease_database.port.release_lease(release).outcome == "replayed"
    assert counters(foundation) == after


@pytest.mark.parametrize("close_via_abort", [False, True], ids=["drain", "gateway-abort"])
def test_fenced_realtime_tts_without_dispatch_settles_original_lease(
    foundation: Foundation,
    prepared: PreparedStream,
    lease_database: LeaseDatabase,
    close_via_abort: bool,
) -> None:
    identity = prepared.request.identity
    finalize = partial(
        prepared.ledger.finalize_realtime_tts,
        gateway_id=identity.gateway_id,
        host_node_id=identity.host_node_id,
    )
    recovery = RealtimeTtsClosureService(ingress=prepared.ingress, ledger=prepared.ledger)
    release = ReleaseLease(identity.lease_id, 1)
    processor = prepared.processor(1)
    _claim(processor, prepared.opening)
    budgets = counters(foundation)
    assert recovery.sweep() == 0
    assert finalize(identity.submit_intent_id) is None
    rejected = lease_database.port.release_lease(release)
    assert (rejected.outcome, rejected.error_code) == ("rejected", "execution_cleanup_pending")

    if close_via_abort:
        abort = ExecutionAbortService(
            ingress=prepared.ingress,
            ledger=prepared.ledger,
            abort=None,
            finalize_realtime_tts=finalize,
            is_realtime_tts=prepared.ledger.is_realtime_tts_submit,
            durable_abort_enabled=True,
        )
        result = abort.abort(
            AbortExecutionRequest(
                identity.submit_intent_id,
                identity.operation_id,
                identity.attempt_id,
                identity.fencing_token,
                "client_cancelled",
                100,
            )
        )
        assert result is not None and result.intent.execution_state is ExecutionState.FAILED
    else:
        _persist_session_close(foundation)
        assert recovery.sweep() == 1

    current = prepared.ledger.get(identity.submit_intent_id)
    assert current is not None and current.execution_state is ExecutionState.FAILED
    assert current.cleanup_state is CleanupState.NOT_REQUIRED
    assert current.error_code is ExecutionErrorCode.GATEWAY_BARRIER_FENCED
    assert current.dispatched_at is None and current.engine_request_id is None
    assert foundation.database.query("SELECT * FROM gateway_realtime_tts_units") == []
    assert foundation.database.query("SELECT * FROM execution_stop_evidence") == []
    assert finalize(identity.submit_intent_id) == current
    assert counters(foundation) == budgets
    _assert_and_replay_release(foundation, lease_database, release, budgets)


@pytest.mark.parametrize("mode", ["abort", "drain"])
async def test_restarted_retirement_sweep_requires_all_original_permits(
    foundation: Foundation,
    prepared: PreparedStream,
    lease_database: LeaseDatabase,
    mode: CancelMode,
) -> None:
    identity = prepared.request.identity
    target = RealtimeTtsExecutionTarget.from_admission(identity)
    ledger = prepared.ledger
    db = foundation.database
    release = ReleaseLease(identity.lease_id, identity.fencing_token)
    budgets = counters(foundation)
    retired: set[str] = set()
    queried: list[str] = []
    first_request: str | None = None

    async def respond(writer: StreamWriter, request: NativeRequest) -> None:
        nonlocal first_request
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK))
        if first_request is None:
            first_request = request.request_id
            writer.write(SPEECH_DONE)
        await writer.drain()

    def observe(request_id: str) -> bool:
        queried.append(request_id)
        return request_id in retired

    async def on_pcm(_start: int, pcm: bytes) -> None:
        assert pcm == _CHUNK

    closure = RealtimeTtsClosureService(ingress=prepared.ingress, ledger=ledger)
    async with _native(respond, retirement=observe) as (port, calls):
        processor = prepared.processor(port)
        claim = _claim(processor, prepared.opening)
        await processor.synthesize(claim, text_seq=1, text=_TEXT, on_pcm=on_pcm)
        with pytest.raises(TtsCallError):
            await processor.synthesize(claim, text_seq=4, text=_TEXT, on_pcm=on_pcm)
        [first, second] = calls
        native = VllmTtsSynthesizer(
            VllmTtsEndpoint(
                address="127.0.0.1",
                port=port,
                served_model="synthetic-tts",
                binding_revision_id=target.binding_revision_id,
                bearer_token=_TOKEN,
                execution_target=target,
            )
        )

        def new_sweep() -> RealtimeTtsRetirementService:
            return RealtimeTtsRetirementService(
                ingress=prepared.ingress,
                ledger=ledger,
                target=target,
                observe=native.observe_realtime_retirement,
            )

        candidate, pending = ledger.list_realtime_tts_retirement_candidates(
            target, limit=2, after=None
        )
        assert (candidate.request_id, pending.request_id) == (first.request_id, second.request_id)
        later = replace(target, instance_generation=target.instance_generation + 1)
        assert ledger.list_realtime_tts_retirement_candidates(later, limit=2, after=None) == ()
        with pytest.raises(StaleSubmissionVersionError):
            ledger.record_realtime_tts_retirement(candidate, later)
        with pytest.raises(SubmissionStoreError):
            ledger.record_realtime_tts_retirement(
                replace(candidate, request_id=second.request_id), target
            )

        retired.add(first.request_id)
        assert await asyncio.to_thread(new_sweep().sweep, limit=1) == 1
        [recorded] = db.query("SELECT * FROM gateway_realtime_tts_unit_retirements")
        ledger.record_realtime_tts_retirement(candidate, target)
        assert db.query("SELECT * FROM gateway_realtime_tts_unit_retirements") == [recorded]
        assert closure.sweep() == 0
        _persist_session_close(foundation, mode)
        retired.clear()  # The original positive response has now expired at the provider.
        assert await asyncio.to_thread(new_sweep().sweep) == 0
        assert queried == [first.request_id, second.request_id]
        assert closure.sweep() == 1
        assert not db.query("SELECT * FROM execution_stop_evidence")
        assert lease_database.port.release_lease(release).error_code == "execution_cleanup_pending"
        assert counters(foundation) == budgets

        retired.add(second.request_id)
        assert await asyncio.to_thread(new_sweep().sweep) == 1
        assert queried == [first.request_id, second.request_id, second.request_id]
        assert closure.sweep() == 0  # The prior page ended here. Wrap before revisiting it.
        assert closure.sweep() == 1
        terminal = ledger.get(identity.submit_intent_id)
        assert terminal is not None
        if mode == "drain":
            assert terminal.execution_state is ExecutionState.EXECUTING
            assert not db.query("SELECT * FROM execution_stop_evidence")
            assert (
                lease_database.port.release_lease(release).error_code == "execution_cleanup_pending"
            )
            assert counters(foundation) == budgets
        else:
            assert terminal.execution_state is ExecutionState.ABORTED
            assert terminal.stop_evidence_kind is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
            [stop] = db.query("SELECT * FROM execution_stop_evidence")
            assert stop["submit_intent_id"] == identity.submit_intent_id
            assert counters(foundation) == budgets
            _assert_and_replay_release(foundation, lease_database, release, budgets)


def test_uncommitted_close_fences_concurrent_tts_send_permit(
    foundation: Foundation, prepared: PreparedStream
) -> None:
    identity = prepared.request.identity
    scope = {"gateway_id": identity.gateway_id, "host_node_id": identity.host_node_id}
    claim = _claim(prepared.processor(1), prepared.opening)
    db = foundation.database
    for grant in realtime_session_grants(db.schema, foundation.speech_role):
        db.query(grant)

    with ThreadPoolExecutor(max_workers=1) as executor, foundation.connection("speech") as close:
        with close.transaction():
            # Match Backend closure's lock before writing the durable fence. The writer
            # under test uses an independently checked-out Gateway role connection.
            assert (
                close.execute(
                    LOCK_ADMISSION_ATTEMPT, (identity.operation_id, identity.attempt_id)
                ).fetchone()
                is not None
            )
            close.execute(_SESSION_CLOSE_SQL, (_DEPLOYMENT, _SESSION, "drain", datetime.now(UTC)))
            sending = executor.submit(
                prepared.ledger.begin_realtime_tts_unit,
                prepared.opening,
                claim,
                _unit_intent(),
                **scope,
            )
            limit = time.monotonic() + 2
            while time.monotonic() < limit:
                if db.query(
                    "SELECT pid FROM pg_stat_activity WHERE usename = %s "
                    "AND %s = ANY(pg_blocking_pids(pid))",
                    (foundation.gateway_role, close.info.backend_pid),
                ):
                    break
                time.sleep(0.01)
            else:
                pytest.fail("expected the Gateway send permit to wait for the closing attempt")
        with pytest.raises(GatewayBarrierFencedError):
            sending.result(timeout=4)

    current = prepared.ledger.finalize_realtime_tts(identity.submit_intent_id, **scope)
    assert current is not None and current.cleanup_state is CleanupState.NOT_REQUIRED
    assert db.query("SELECT * FROM gateway_realtime_tts_units") == []


def test_durable_unit_permit_with_no_response_remains_a_possible_send(
    foundation: Foundation, prepared: PreparedStream, lease_database: LeaseDatabase
) -> None:
    identity = prepared.request.identity
    claim = _claim(prepared.processor(1), prepared.opening)
    # Simulate loss of the Gateway after commit and before any response can be
    # persisted. Recovery cannot tell where the original invocation stopped.
    prepared.ledger.begin_realtime_tts_unit(
        prepared.opening,
        claim,
        _unit_intent(),
        gateway_id=identity.gateway_id,
        host_node_id=identity.host_node_id,
    )
    _persist_session_close(foundation)
    recovery = RealtimeTtsClosureService(ingress=prepared.ingress, ledger=prepared.ledger)
    assert recovery.sweep() == 1
    current = prepared.ledger.get(identity.submit_intent_id)
    assert current is not None and current.execution_state is ExecutionState.EXECUTING
    assert current.engine_request_id is None and current.generated_pcm_samples == 0
    assert foundation.database.query("SELECT * FROM execution_stop_evidence") == []
    rejected = lease_database.port.release_lease(ReleaseLease(identity.lease_id, 1))
    assert (rejected.outcome, rejected.error_code) == ("rejected", "execution_cleanup_pending")


def test_backend_abort_recovers_original_tts_target_without_releasing_budget(
    foundation: Foundation, prepared: PreparedStream, lease_database: LeaseDatabase
) -> None:
    identity = prepared.request.identity
    scope = {"gateway_id": identity.gateway_id, "host_node_id": identity.host_node_id}
    db = foundation.database
    for grant in realtime_cleanup_grants(db.schema, foundation.speech_role):
        db.query(grant)

    claim = _claim(prepared.processor(1), prepared.opening)
    prepared.ledger.begin_realtime_tts_unit(prepared.opening, claim, _unit_intent(), **scope)
    _persist_session_close(foundation, "abort")
    budgets = counters(foundation)

    with foundation.connection("speech") as cleanup:
        (target,) = read_abort_targets(cleanup, _DEPLOYMENT, _SESSION, **scope)
        assert target == RealtimeAbortTarget(
            submit_intent_id=identity.submit_intent_id,
            operation_id=identity.operation_id,
            attempt_id=identity.attempt_id,
            pool_id=identity.pool_id,
            fencing_token=identity.fencing_token,
            reason="client_cancelled",
        )
        for wrong_scope in (
            scope | {"gateway_id": "gateway-other"},
            scope | {"host_node_id": "host-other"},
        ):
            assert read_abort_targets(cleanup, _DEPLOYMENT, _SESSION, **wrong_scope) == ()
        assert read_abort_targets(cleanup, "deployment-other", _SESSION, **scope) == ()
    assert db.query("SELECT submit_intent_id FROM gateway_abort_intents") == []

    abort = ExecutionAbortService(
        ingress=prepared.ingress,
        ledger=prepared.ledger,
        abort=None,
        finalize_realtime_tts=partial(prepared.ledger.finalize_realtime_tts, **scope),
        is_realtime_tts=prepared.ledger.is_realtime_tts_submit,
        durable_abort_enabled=True,
    )
    result = abort.abort(
        AbortExecutionRequest(
            target.submit_intent_id,
            target.operation_id,
            target.attempt_id,
            target.fencing_token,
            target.reason,
            100,
        )
    )
    assert result is not None and result.intent.execution_state is ExecutionState.EXECUTING
    assert db.query("SELECT submit_intent_id FROM gateway_abort_intents") == [
        {"submit_intent_id": identity.submit_intent_id}
    ]
    assert db.query("SELECT submit_intent_id FROM execution_stop_evidence") == []
    rejected = lease_database.port.release_lease(ReleaseLease(identity.lease_id, 1))
    assert (rejected.outcome, rejected.error_code) == ("rejected", "execution_cleanup_pending")
    assert counters(foundation) == budgets


@pytest.mark.parametrize("native_done", [False, True], ids=["no-done", "all-done"])
async def test_sent_realtime_tts_requires_original_generation_stop_before_release(
    foundation: Foundation,
    prepared: PreparedStream,
    lease_database: LeaseDatabase,
    native_done: bool,
) -> None:
    identity = prepared.request.identity
    key = identity.submit_intent_id
    release = ReleaseLease(identity.lease_id, 1)
    db = foundation.database
    budgets = counters(foundation)

    async def respond(writer: StreamWriter, request: NativeRequest) -> None:
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK))
        if native_done:
            writer.write(SPEECH_DONE)
        await writer.drain()

    async def on_pcm(_start: int, pcm: bytes) -> None:
        assert pcm == _CHUNK

    async with _native(respond) as (port, calls):
        processor = prepared.processor(port)
        claim = _claim(processor, prepared.opening)
        if native_done:
            await processor.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=on_pcm)
        else:
            with pytest.raises(TtsCallError):
                await processor.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=on_pcm)
        assert len(calls) == 1
        _persist_session_close(foundation)
        with pytest.raises(GatewayBarrierFencedError):
            await processor.synthesize(claim, text_seq=1, text=_TEXT, on_pcm=on_pcm)
        assert len(calls) == 1

    [unit] = db.query("SELECT request_id FROM gateway_realtime_tts_units")
    assert unit["request_id"] == calls[0].request_id
    assert len(db.query("SELECT * FROM gateway_realtime_tts_unit_terminals")) == int(native_done)
    original = prepared.ledger.get(key)
    assert original is not None and original.execution_state is ExecutionState.EXECUTING
    assert original.dispatched_at is not None

    source = ScriptedTerminations()
    real_generation = termination_evidence_for(
        key,
        instance_id=identity.instance_id,
        instance_generation=identity.instance_generation,
    )
    termination = ExecutionRecoveryService(
        ingress=prepared.ingress,
        ledger=prepared.ledger,
        submissions=ExecutionQueryService(ingress=prepared.ingress, ledger=prepared.ledger),
        terminations=source,
    )

    for observation in (
        None,
        replace(real_generation, instance_generation=identity.instance_generation + 1),
        replace(real_generation, resources_released=False),
    ):
        if observation is not None:
            source.evidence[key] = observation
        sweep = RealtimeTtsClosureService(
            ingress=prepared.ingress, ledger=prepared.ledger, termination_recovery=termination
        )
        assert sweep.sweep() == 1
        assert prepared.ledger.get(key) == original
        assert db.query("SELECT * FROM execution_stop_evidence") == []
        rejected = lease_database.port.release_lease(release)
        assert (rejected.outcome, rejected.error_code) == ("rejected", "execution_cleanup_pending")
        assert counters(foundation) == budgets

    source.evidence[key] = real_generation
    recovery = RealtimeTtsClosureService(
        ingress=prepared.ingress, ledger=prepared.ledger, termination_recovery=termination
    )
    assert recovery.sweep() == 1
    settled = prepared.ledger.get(key)
    assert settled is not None and settled.execution_state is ExecutionState.ABORTED
    assert settled.cleanup_state is CleanupState.COMPLETE
    assert settled.stop_evidence_kind is StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER
    assert recovery.sweep() == 0
    [stop] = db.query("SELECT submit_intent_id FROM execution_stop_evidence")
    assert stop["submit_intent_id"] == key
    assert counters(foundation) == budgets
    _assert_and_replay_release(foundation, lease_database, release, budgets)
