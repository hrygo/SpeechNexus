"""Real PostgreSQL and the production Gateway role decide durable native sends."""

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from io import StringIO
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from tests.integration.test_realtime_session_admission_pg import (
    _CONNECTION,
    _DEPLOYMENT,
    AdmissionDatabase,
    ClosurePorts,
    _assert_held_reservations,
    _cleanup_events,
    _db_now,
    _mark_unknown,
    _stream_open,
    _submission,
    _wait_for_blocker,
)
from tests.integration.test_realtime_session_admission_pg import (
    admission_database as admission_database,
)
from tests.integration.test_realtime_session_admission_pg import (
    closure_ports as closure_ports,
)
from tests.integration.test_realtime_session_admission_pg import (
    database as database,
)
from tests.integration.test_realtime_session_admission_pg import (
    realtime_cleanup_env as realtime_cleanup_env,
)
from tests.unit.gateway.test_vllm_asr import response_bytes

from speechnexus_backend.speech.application.realtime_session_cleanup import RealtimeSessionCleanup
from speechnexus_backend.speech.domain.leases import QuarantineLease
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.workers.lease_reconciler import main as run_lease_reconciler
from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_asr_closure import RealtimeAsrClosureService
from speechnexus_gateway.application.realtime_asr_processing import (
    RealtimeAsrCompletedSegment,
    RealtimeAsrSegment,
)
from speechnexus_gateway.application.realtime_asr_segments import (
    RealtimeAsrSegmentDispatch,
    RealtimeAsrSegmentIntent,
)
from speechnexus_gateway.application.realtime_stream_opening import RealtimeStreamOpening
from speechnexus_gateway.application.realtime_stream_preparation import RealtimeStreamPreparation
from speechnexus_gateway.domain.asr import AsrPolicy, RealtimeAsrExecutionTarget
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamClaim, RealtimeStreamIdentity
from speechnexus_gateway.domain.submission import (
    CleanupState,
    ExecutionCleanupPendingError,
    ExecutionState,
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    StopEvidenceKind,
    SubmissionOutcomeUnknownError,
    SubmissionStoreError,
    SubmitIntentConflictError,
)
from speechnexus_gateway.infrastructure.postgres_pool import GatewayConnection, gateway_pool
from speechnexus_gateway.infrastructure.process_ownership import ProcessIngressOwnership
from speechnexus_gateway.infrastructure.realtime_asr_native import RealtimeAsrNative
from speechnexus_gateway.infrastructure.realtime_asr_processor import RealtimeAsrRuntime
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.infrastructure.vllm_asr import VllmAsrEndpoint, VllmAsrRecognizer
from speechnexus_portable_sql.clock import to_epoch_us

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class SegmentStream:
    ledger: PostgresSubmissionLedger
    opening: RealtimeStreamIdentity
    claim: RealtimeStreamClaim
    intent: RealtimeAsrSegmentIntent
    sessions: PostgresRealtimeSessions
    session_id: str
    baseline: dict[str, list[dict[str, Any]]]

    @property
    def scope(self) -> dict[str, str]:
        identity = self.claim.request.identity
        return {"gateway_id": identity.gateway_id, "host_node_id": identity.host_node_id}

    def begin(self, intent: RealtimeAsrSegmentIntent | None = None) -> RealtimeAsrSegmentDispatch:
        return self.ledger.begin_realtime_asr_segment(
            self.opening, self.claim, intent or self.intent, **self.scope
        )

    def complete(self, dispatch: RealtimeAsrSegmentDispatch) -> None:
        self.ledger.record_realtime_asr_segment_terminal(
            dispatch,
            engine_request_id=dispatch.engine_request_id,
            policy_digest=dispatch.intent.policy.digest,
            **self.scope,
        )


@pytest.fixture
def segment_stream(
    admission_database: AdmissionDatabase, closure_ports: ClosurePorts
) -> SegmentStream:
    db = admission_database
    sessions = db.store(database_clock=True)
    session = db.create_session(sessions)
    baseline = db.snapshot()
    receipt = sessions.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    request, parent = _submission(db, session, receipt, "stage-review")
    ledger = closure_ports.gateway
    assert ledger.add(parent, request_document=request.request_document) is None
    identity = parent.identity
    opening = _stream_open(identity, receipt)
    claim = ledger.claim_realtime_stream(
        opening, gateway_id=identity.gateway_id, host_node_id=identity.host_node_id
    )
    parameters = session.plan.effective_configuration["parameters"]["asr"]
    first = RealtimeAsrSegmentIntent(
        segment_seq=0,
        start_sample=0,
        end_sample=claim.pcm.sample_rate_hz // 10,
        sample_rate_hz=claim.pcm.sample_rate_hz,
        wire_pcm_digest="sha256:" + "a" * 64,
        native_pcm_digest="sha256:" + "b" * 64,
        native_sample_count=1600,
        policy=AsrPolicy(
            identity.policy_revision_id,
            language=parameters["language"],
            timeout_seconds=parameters["final_deadline_ms"] / 1000,
        ),
        served_model="asr-test-model",
    )
    return SegmentStream(ledger, opening, claim, first, sessions, session.session_id, baseline)


def test_each_segment_gets_one_send_only_after_the_previous_terminal(
    admission_database: AdmissionDatabase, segment_stream: SegmentStream
) -> None:
    db, stream = admission_database, segment_stream
    key = stream.opening.submit_intent_id
    with pytest.raises(InvalidExecutionRequestError):
        stream.begin(replace(stream.intent, segment_seq=1))
    assert db.rows("gateway_realtime_asr_segments") == []
    first = stream.begin()
    [intent] = db.rows("gateway_realtime_asr_segments")
    assert intent["native_request_id"] == first.request_id
    parent = stream.ledger.get(key)
    assert parent is not None and parent.execution_state is ExecutionState.EXECUTING
    assert parent.engine_request_id != first.engine_request_id
    assert parent.dispatched_at == first.recorded_at

    with pytest.raises(SubmitIntentConflictError):
        stream.begin()
    second_intent = replace(
        stream.intent,
        segment_seq=1,
        start_sample=stream.intent.end_sample,
        end_sample=2 * stream.intent.end_sample,
    )
    with pytest.raises(ExecutionCleanupPendingError):
        stream.begin(second_intent)
    assert db.rows("gateway_realtime_asr_segments") == [intent]

    stream.complete(first)
    stream.complete(first)
    [terminal] = db.rows("gateway_realtime_asr_segment_terminals")
    assert terminal["engine_request_id"] == first.engine_request_id
    overlap = replace(second_intent, start_sample=0, native_sample_count=3200)
    with pytest.raises(InvalidExecutionRequestError, match="overlaps a committed range"):
        stream.begin(overlap)
    second = stream.begin(second_intent)
    assert second.request_id != first.request_id
    assert stream.ledger.get(key) == parent
    assert db.rows("execution_stop_evidence") == []


async def test_preview_prefix_uses_original_lease_and_cannot_publish_final(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
    tmp_path: Path,
) -> None:
    db, review = admission_database, segment_stream
    ledger = review.ledger
    session = review.sessions.get(_DEPLOYMENT, review.session_id)
    receipt = review.sessions.query_connection(_DEPLOYMENT, review.session_id, _CONNECTION)
    request, parent = _submission(db, session, receipt, "stage-preview")
    identity = request.identity
    opening = _stream_open(identity, receipt)
    authorization = "aa" * 32
    prefixes: list[tuple[int, int]] = []
    hypotheses: list[str] = []
    hold_second = False
    second_preview = asyncio.Event()
    finish_second = asyncio.Event()

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            assert headers.startswith(b"POST /v1/audio/transcriptions HTTP/1.1\r\n")
            fields = {
                key.lower(): value.strip()
                for key, value in (line.split(b":", 1) for line in headers.splitlines()[1:] if line)
            }
            assert fields[b"authorization"] == f"Bearer {authorization}".encode()
            native_id = fields[b"x-request-id"].decode()
            await reader.readexactly(int(fields[b"content-length"]))
            [row] = [
                row
                for row in db.rows("gateway_realtime_asr_segments")
                if row["native_request_id"] == native_id
            ]
            assert row["submit_intent_id"] == opening.submit_intent_id
            prefixes.append((row["start_sample"], row["end_sample"]))
            body = response_bytes(text=f"合成预览 {row['segment_seq']}").replace(
                b"transcribe-request-1", f"transcribe-{native_id}".encode()
            )
            head, tail = body.split(b"\n\n", 1)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                + f"X-Request-ID: {native_id}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                + head
                + b"\n\n"
            )
            await writer.drain()
            if hold_second:
                await finish_second.wait()
            writer.write(tail)
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async def preview(text: str) -> None:
        hypotheses.append(text)
        if len(hypotheses) == 2:
            second_preview.set()

    target = RealtimeAsrExecutionTarget(
        identity.host_node_id,
        identity.gateway_id,
        identity.pool_id,
        identity.instance_id,
        identity.instance_generation,
        identity.binding_revision_id,
    )
    ownership = ProcessIngressOwnership(
        tmp_path, node_id=identity.host_node_id, gateway_id=identity.gateway_id
    )
    try:
        async with await asyncio.start_server(respond, "127.0.0.1", 0) as native_server:
            recognizer = VllmAsrRecognizer(
                VllmAsrEndpoint(
                    "127.0.0.1",
                    native_server.sockets[0].getsockname()[1],
                    "synthetic-asr",
                    identity.binding_revision_id,
                    bearer_token=authorization,
                    execution_target=target,
                    require_correlation_echo=True,
                )
            )
            ingress = GatewayIngress(ownership)
            RealtimeStreamPreparation(ingress, ledger).prepare(request)
            review_opening = RealtimeStreamOpening(
                ingress, ledger, validate_request=RealtimeAsrNative(recognizer).validate_request
            )
            with pytest.raises(InvalidExecutionRequestError, match="does not match"):
                review_opening.claim(opening)

            native = RealtimeAsrNative(recognizer, stage_role="asr_preview")
            transport = RealtimeStreamOpening(
                ingress, ledger, validate_request=native.validate_request
            )
            claim = transport.claim(opening, required_stage_role="asr_preview")
            interval = claim.preview_interval_samples
            assert interval is not None

            def window(seq: int, start: int, end: int) -> RealtimeAsrSegment:
                return RealtimeAsrSegment(
                    seq, start, end, claim.pcm.sample_rate_hz, b"\x01\x00" * (end - start)
                )

            runtime = RealtimeAsrRuntime(ingress, ledger, native)
            async with runtime.open(claim) as processor:
                with pytest.raises(InvalidExecutionRequestError, match="shorter than"):
                    await processor.transcribe(window(0, 0, interval - 1), on_preview=preview)
                first = await processor.transcribe(window(0, 0, interval), on_preview=preview)
                assert isinstance(first, RealtimeAsrCompletedSegment)
                assert first.text == hypotheses[0] == "合成预览 0"
                with pytest.raises(InvalidExecutionRequestError, match="requires the original"):
                    transport.ensure_asr_final(opening, claim, first.dispatch, draining=False)
                for start, end in ((1, 2 * interval + 1), (0, 2 * interval - 1)):
                    with pytest.raises(InvalidExecutionRequestError, match="extend the original"):
                        await processor.transcribe(window(1, start, end), on_preview=preview)
                with pytest.raises(SubmitIntentConflictError):
                    await processor.transcribe(window(0, 0, interval), on_preview=preview)

                hold_second = True
                working = asyncio.create_task(
                    processor.transcribe(window(1, 0, 2 * interval), on_preview=preview)
                )
                try:
                    await asyncio.wait_for(second_preview.wait(), timeout=3)
                    closed = review.sessions.cancel(_DEPLOYMENT, review.session_id, "drain", None)
                    assert closed.status == "draining" and not closed.cleanup_complete
                    held = ledger.finalize_realtime_asr(opening.submit_intent_id, **review.scope)
                    assert held is not None and held.execution_state is ExecutionState.EXECUTING
                    assert db.rows("execution_stop_evidence") == []
                    with pytest.raises(GatewayBarrierFencedError):
                        await processor.transcribe(window(2, 0, 3 * interval), on_preview=preview)
                    finish_second.set()
                    second = await working
                    assert isinstance(second, RealtimeAsrCompletedSegment)
                    assert second.text == hypotheses[1] == "合成预览 1"
                    assert first.dispatch.request_id != second.dispatch.request_id
                finally:
                    finish_second.set()
                    working.cancel()
                    await asyncio.gather(working, return_exceptions=True)

            assert prefixes == [(0, interval), (0, 2 * interval)]
            stopped = ledger.finalize_realtime_asr(opening.submit_intent_id, **review.scope)
            assert stopped is not None and stopped.execution_state is ExecutionState.SUCCEEDED
            assert stopped.stop_evidence_kind is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
            ledger.finalize_realtime_asr(review.opening.submit_intent_id, **review.scope)
    finally:
        ownership.close()

    [evidence] = db.rows("execution_stop_evidence")
    assert evidence["submit_intent_id"] == parent.identity.submit_intent_id
    _assert_held_reservations(db, review.baseline, remaining={"stage-preview", "stage-review"})
    cleanup = RealtimeSessionCleanup(
        review.sessions, closure_ports.leases, deployment_id=_DEPLOYMENT
    )
    [settled] = cleanup.run_once(limit=4)
    assert settled.decision == "settled"
    _assert_held_reservations(db, review.baseline, remaining=set())


def test_native_sample_count_mismatch_cannot_begin(
    admission_database: AdmissionDatabase, segment_stream: SegmentStream
) -> None:
    db, stream = admission_database, segment_stream
    wrong_count = replace(stream.intent, native_sample_count=stream.intent.native_sample_count + 1)
    with pytest.raises(InvalidExecutionRequestError):
        stream.begin(wrong_count)
    assert db.rows("gateway_realtime_asr_segments") == []
    parent = stream.ledger.get(stream.opening.submit_intent_id)
    assert parent is not None and parent.execution_state is ExecutionState.SUBMITTING


def test_matching_terminal_can_arrive_after_a_durable_close_fences_the_next_send(
    admission_database: AdmissionDatabase, segment_stream: SegmentStream
) -> None:
    db, stream = admission_database, segment_stream
    first = stream.begin()
    with pytest.raises(InvalidExecutionRequestError):
        stream.ledger.record_realtime_asr_segment_terminal(
            first,
            engine_request_id="transcribe-wrong-native-request",
            policy_digest=first.intent.policy.digest,
            **stream.scope,
        )
    assert db.rows("gateway_realtime_asr_segment_terminals") == []
    session = stream.sessions.cancel(_DEPLOYMENT, stream.session_id, "abort", None)
    assert session.status == "draining"
    with pytest.raises(GatewayBarrierFencedError):
        stream.begin(replace(stream.intent, segment_seq=1))
    stream.complete(first)
    [terminal] = db.rows("gateway_realtime_asr_segment_terminals")
    assert terminal["engine_request_id"] == first.engine_request_id
    assert db.rows("execution_stop_evidence") == []
    assert all(lease["budget_released_at_us"] is None for lease in db.rows("admission_leases"))


def test_drain_finalizes_original_requests_and_prepared_sibling_after_restart(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
    realtime_cleanup_env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db, stream = admission_database, segment_stream
    key = stream.opening.submit_intent_id
    session = stream.sessions.get(_DEPLOYMENT, stream.session_id)
    receipt = stream.sessions.query_connection(_DEPLOYMENT, stream.session_id, _CONNECTION)
    assert receipt is not None
    preview_request, preview = _submission(db, session, receipt, "stage-preview")
    assert stream.ledger.add(preview, request_document=preview_request.request_document) is None

    first = stream.begin()
    stream.complete(first)
    second = stream.begin(
        replace(
            stream.intent,
            segment_seq=1,
            start_sample=stream.intent.end_sample,
            end_sample=2 * stream.intent.end_sample,
        )
    )
    stream.complete(second)
    assert stream.ledger.list_closing_realtime_asr(**stream.scope, limit=10) == ()
    assert stream.ledger.finalize_realtime_asr(key, **stream.scope) is None
    assert db.rows("execution_stop_evidence") == []

    drain = stream.sessions.cancel(_DEPLOYMENT, stream.session_id, "drain", None)
    assert drain.status == "draining" and not drain.cleanup_complete
    pool = gateway_pool(closure_ports.gateway_dsn.get_secret_value(), schema=db.database.schema)
    pool.open()
    try:
        reopened = PostgresSubmissionLedger(pool)
        preview_key = preview.identity.submit_intent_id
        ordered = tuple(sorted((key, preview_key)))
        assert reopened.list_unfinished(**stream.scope, limit=500) == []
        assert reopened.list_closing_realtime_asr(**stream.scope, limit=1) == ordered[:1]
        assert (
            reopened.list_closing_realtime_asr(
                **stream.scope, limit=1, after_submit_intent_id=ordered[0]
            )
            == ordered[1:]
        )
        ownership = ProcessIngressOwnership(
            tmp_path, node_id=stream.scope["host_node_id"], gateway_id=stream.scope["gateway_id"]
        )
        try:
            recovery = RealtimeAsrClosureService(ingress=GatewayIngress(ownership), ledger=reopened)
            assert recovery.sweep(limit=1) == 1
            assert recovery.sweep(limit=1) == 1
            assert recovery.sweep(limit=1) == 0
        finally:
            ownership.close()
        stopped = reopened.get(key)
        declined = reopened.get(preview_key)
        assert stopped is not None and stopped.execution_state is ExecutionState.SUCCEEDED
        assert stopped.stop_evidence_kind is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
        assert stopped.terminated_at is not None and stopped.terminated_at >= second.recorded_at
        assert declined is not None and declined.execution_state is ExecutionState.FAILED
        assert (
            declined.cleanup_state is CleanupState.NOT_REQUIRED and declined.dispatched_at is None
        )
        assert declined.engine_request_id is None
        assert reopened.finalize_realtime_asr(key, **stream.scope) == stopped
        assert reopened.finalize_realtime_asr(preview_key, **stream.scope) == declined
        assert reopened.list_closing_realtime_asr(**stream.scope, limit=10) == ()
    finally:
        pool.close()

    [evidence] = db.rows("execution_stop_evidence")
    assert evidence["submit_intent_id"] == key
    assert evidence["execution_stopped"] == evidence["resources_released"] == 1
    _assert_held_reservations(db, stream.baseline, remaining={"stage-preview", "stage-review"})
    for name, value in realtime_cleanup_env.items():
        monkeypatch.setenv(name, value)
    output = StringIO()
    args = ["--realtime-deployment-id", _DEPLOYMENT, "--limit", "4"]
    assert run_lease_reconciler(args, out=output) == 0
    assert _cleanup_events(output.getvalue().encode().splitlines()) == [
        (stream.session_id, "settled")
    ]
    closed = stream.sessions.get(_DEPLOYMENT, stream.session_id)
    assert closed.status == "closed" and closed.cleanup_complete
    _assert_held_reservations(db, stream.baseline, remaining=set())
    assert db.rows("execution_stop_evidence") == [evidence]
    replay = StringIO()
    assert run_lease_reconciler(args, out=replay) == 0
    assert _cleanup_events(replay.getvalue().encode().splitlines()) == []


def test_abort_preserves_budget_until_outstanding_segment_has_matching_terminal(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
) -> None:
    db, stream = admission_database, segment_stream
    key = stream.opening.submit_intent_id
    first = stream.begin()
    abort = stream.sessions.request_disconnect(_DEPLOYMENT, stream.session_id, _CONNECTION)
    assert abort.status == "draining" and not abort.cleanup_complete
    held = stream.ledger.get(key)
    assert held is not None and held.execution_state is ExecutionState.EXECUTING
    assert stream.ledger.finalize_realtime_asr(key, **stream.scope) == held
    assert db.rows("execution_stop_evidence") == []
    cleanup = RealtimeSessionCleanup(
        db.store(database_clock=True), closure_ports.leases, deployment_id=_DEPLOYMENT
    )
    [pending] = cleanup.run_once(limit=4)
    assert pending.decision == "pending"
    _assert_held_reservations(db, stream.baseline, remaining={"stage-review"})
    with pytest.raises(GatewayBarrierFencedError):
        stream.begin(replace(stream.intent, segment_seq=1))

    stream.complete(first)
    stopped = stream.ledger.finalize_realtime_asr(key, **stream.scope)
    assert stopped is not None and stopped.execution_state is ExecutionState.ABORTED
    assert stopped.stop_evidence_kind is StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
    _assert_held_reservations(db, stream.baseline, remaining={"stage-review"})
    [settled] = cleanup.run_once(limit=4)
    assert settled.decision == "settled"
    _assert_held_reservations(db, stream.baseline, remaining=set())


def test_late_terminal_cannot_replace_whole_instance_proof_for_isolated_lease(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
) -> None:
    db, stream = admission_database, segment_stream
    key = stream.opening.submit_intent_id
    first = stream.begin()
    current = stream.ledger.get(key)
    assert current is not None
    unknown = _mark_unknown(db, stream.ledger, current)
    assert unknown.error_code is not None
    isolated = closure_ports.leases.quarantine_lease(
        QuarantineLease(
            unknown.identity.lease_id, unknown.error_code.value, to_epoch_us(_db_now(db))
        )
    )
    assert isolated.outcome == "committed"
    stream.sessions.cancel(_DEPLOYMENT, stream.session_id, "abort", None)
    stream.complete(first)
    assert stream.ledger.finalize_realtime_asr(key, **stream.scope) == unknown
    cleanup = RealtimeSessionCleanup(
        db.store(database_clock=True), closure_ports.leases, deployment_id=_DEPLOYMENT
    )
    [pending] = cleanup.run_once(limit=4)
    assert pending.decision == "pending"
    assert db.rows("execution_stop_evidence") == []
    [review] = [
        lease for lease in db.rows("admission_leases") if lease["lease_id"] == isolated.lease_id
    ]
    assert review["lease_state"] == "quarantined" and review["budget_released_at_us"] is None
    [instance] = db.rows("engine_instances")
    assert instance["quarantined_slots"] == 1


def test_foreign_segment_terminal_cannot_authorize_stage_stop(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
) -> None:
    db, stream = admission_database, segment_stream
    key = stream.opening.submit_intent_id
    stream.complete(stream.begin())
    # Simulate an inconsistent terminal attestable under the FK but for another request.
    db.database.admin.execute(
        sql.SQL("UPDATE {} SET engine_request_id = %s WHERE submit_intent_id = %s").format(
            sql.Identifier(db.database.schema, "gateway_realtime_asr_segment_terminals")
        ),
        ("transcribe-foreign-request", key),
    )
    stream.sessions.cancel(_DEPLOYMENT, stream.session_id, "drain", None)
    with pytest.raises(SubmissionStoreError):
        stream.ledger.finalize_realtime_asr(key, **stream.scope)
    assert db.rows("execution_stop_evidence") == []
    cleanup = RealtimeSessionCleanup(
        db.store(database_clock=True), closure_ports.leases, deployment_id=_DEPLOYMENT
    )
    [pending] = cleanup.run_once(limit=4)
    assert pending.decision == "pending"
    _assert_held_reservations(db, stream.baseline, remaining={"stage-review"})


def test_competing_first_segments_share_one_database_send_permission(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
) -> None:
    database = admission_database.database
    stream = segment_stream
    with ThreadPoolExecutor(max_workers=2) as workers:
        with database.pool.connection(timeout=5) as blocker:
            blocker.execute(
                "SELECT pool_id FROM resource_pools WHERE pool_id = ? FOR UPDATE",
                (stream.claim.request.identity.pool_id,),
            )
            first = workers.submit(stream.begin)
            _wait_for_blocker(
                database,
                blocker.info.backend_pid,
                writer_role=closure_ports.gateway_role,
                relation="resource_pools",
            )
            second = workers.submit(stream.begin)
            assert admission_database.rows("gateway_realtime_asr_segments") == []
        outcomes = [attempt.exception(timeout=10) for attempt in (first, second)]
    assert outcomes.count(None) == 1
    assert sum(isinstance(error, SubmitIntentConflictError) for error in outcomes) == 1
    assert len(admission_database.rows("gateway_realtime_asr_segments")) == 1


def test_gateway_role_cannot_rewrite_or_delete_native_segment_history(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
) -> None:
    db, stream = admission_database, segment_stream
    stream.complete(stream.begin())
    with psycopg.connect(closure_ports.gateway_dsn.get_secret_value(), autocommit=True) as gateway:
        for table, column in (
            ("gateway_realtime_asr_segments", "recorded_at_us"),
            ("gateway_realtime_asr_segment_terminals", "observed_at_us"),
        ):
            name = sql.Identifier(db.database.schema, table)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                gateway.execute(sql.SQL("DELETE FROM {} WHERE FALSE").format(name))
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                gateway.execute(
                    sql.SQL("UPDATE {} SET {} = 1 WHERE FALSE").format(name, sql.Identifier(column))
                )


def test_committed_intent_with_lost_acknowledgment_never_reissues_send_permission(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    segment_stream: SegmentStream,
) -> None:
    db = admission_database
    pool = gateway_pool(closure_ports.gateway_dsn.get_secret_value(), schema=db.database.schema)
    pool.open()
    try:
        real_connection = pool.connection

        @contextmanager
        def lose_ack(*, timeout: float) -> Iterator[GatewayConnection]:
            with real_connection(timeout=timeout) as connection:
                yield connection
            raise psycopg.OperationalError("synthetic loss after committing the segment intent")

        lost_reply_stream = replace(segment_stream, ledger=PostgresSubmissionLedger(pool))
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(pool, "connection", lose_ack)
            with pytest.raises(SubmissionOutcomeUnknownError):
                lost_reply_stream.begin()
    finally:
        pool.close()
    [intent] = db.rows("gateway_realtime_asr_segments")
    assert intent["segment_seq"] == 0
    assert db.rows("gateway_realtime_asr_segment_terminals") == []
    with pytest.raises(SubmitIntentConflictError):
        segment_stream.begin()
    assert db.rows("gateway_realtime_asr_segments") == [intent]
