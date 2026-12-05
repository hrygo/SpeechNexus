"""The Gateway's real PostgreSQL writer and native TCP transport share one TTS identity."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb
from starlette.types import Message
from starlette.websockets import WebSocket
from tests.integration.test_coordination_foundation import Foundation
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_gateway_stop_evidence import counters, new_pool
from tests.integration.test_gateway_submit_ledger import identity_for
from tests.integration.test_tts_durable_pg import database as database
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm

from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_fence_grants,
    gateway_realtime_stream_claim_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_gateway.application.abort_execution import ExecutionAbortService
from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.realtime_stream_preparation import RealtimeStreamPreparation
from speechnexus_gateway.domain.abort_intent import AbortExecutionRequest
from speechnexus_gateway.domain.canonical import JsonValue, canonical_json, command_digest
from speechnexus_gateway.domain.output_intervals import OutputLimitExceededError
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamIdentity, RealtimeTtsClaim
from speechnexus_gateway.domain.submission import (
    ExecutionCleanupPendingError,
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    SubmissionOutcomeUnknownError,
    SubmitIntentConflictError,
    SubmitRequest,
    derived_output_stream_id,
)
from speechnexus_gateway.domain.tts import (
    BuiltinVoiceBinding,
    RealtimeTtsExecutionTarget,
    TtsCallError,
    TtsEngineFormat,
    TtsFailure,
    TtsPolicy,
)
from speechnexus_gateway.infrastructure.postgres_pool import GatewayConnection
from speechnexus_gateway.infrastructure.process_ownership import ProcessIngressOwnership
from speechnexus_gateway.infrastructure.realtime_tts_processor import RealtimeTtsProcessor
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger
from speechnexus_gateway.infrastructure.vllm_tts import VllmTtsEndpoint
from speechnexus_gateway.interfaces.http.realtime_stream_socket import StreamEvents
from speechnexus_gateway.interfaces.http.realtime_tts_stream import _PcmOutput
from speechnexus_portable_sql.claims import bucket_for
from speechnexus_portable_sql.clock import to_epoch_us
from speechnexus_portable_sql.realtime_fence import LOCK_ADMISSION_ATTEMPT

pytestmark = pytest.mark.integration

_DEPLOYMENT = "deployment-realtime-tts"
_SESSION = "session-realtime-tts"
_CONNECTION = "conn-realtime-tts"
_TEXT = "Synthetic realtime speech."
_VOICE = BuiltinVoiceBinding("voice-test", "1", "voice-revision-test", "Vivian")
_TOKEN = "b" * 64
_SAMPLE_RATE = 24000
_MAX_OUTPUT_MS = 100
_SAMPLE_CAP = _SAMPLE_RATE * _MAX_OUTPUT_MS // 1000
_CHUNK = b"\x01\x00" * (_SAMPLE_CAP // 2)
_CREDIT = 512
_MAX_MESSAGE = 4096
_SYNTHETIC_DIGEST = "sha256:" + "a" * 64
_POLICY = TtsPolicy(
    "policy-test",
    _VOICE.native_speaker_id,
    engine_format=TtsEngineFormat.PCM,
    language="en",
    max_audio_ms=1000,
    timeout_seconds=8,
)


def _seed_admission(foundation: Foundation) -> SubmitRequest:
    """Seed the scheduler's original authority so the production Gateway can prepare it."""
    db = foundation.database
    now = datetime.now(UTC)
    expires = now + timedelta(minutes=5)
    command: dict[str, JsonValue] = {
        "schema_version": "1.0.0",
        "kind": "tts",
        "task_kind": "tts_realtime",
        "stage_role": "tts_talker",
        "resources": {
            "voice": {"id": _VOICE.voice_id, "revision": _VOICE.voice_revision},
            "voice_kind": "builtin",
            "voice_material": None,
            "vocabulary": [],
            "vocabulary_source": None,
            "pronunciation": [],
            "pronunciation_source": None,
        },
        "text": None,
        "text_stream": {"stream_id": _CONNECTION, "stream_epoch": 1},
        "parameters": {
            "text_commit_mode": "explicit",
            "audio_delivery": "chunked",
            "language": "en",
            "pronunciation_revision": None,
            "instructions": None,
            "speed": 1,
            "seed": None,
            "planner": {"max_chars": _CREDIT, "max_wait_ms": 500},
            "response_format": "pcm",
        },
    }
    identity = replace(
        identity_for(
            "lease-realtime-tts",
            submit_intent_id="submit-realtime-tts",
            attempt_id="attempt-realtime-tts",
            max_output_audio_ms=_MAX_OUTPUT_MS,
        ),
        operation_id="operation-realtime-tts",
        voice_revision_id=_VOICE.voice_revision_id,
        deadline_at=expires,
        command_digest=command_digest(command),
    )
    session_command: dict[str, JsonValue] = {
        "output": {"encoding": "pcm_s16le", "sample_rate_hz": _SAMPLE_RATE, "channels": 1},
        "voice_revision_id": _VOICE.voice_revision_id,
        "gateway_policy_digest": _POLICY.digest,
    }
    limits: dict[str, JsonValue] = {
        "max_output_audio_ms": _MAX_OUTPUT_MS,
        "max_message_bytes": _MAX_MESSAGE,
        "max_session_duration_ms": 300_000,
        "input_credit_codepoints": _CREDIT,
        "output_credit_samples": _SAMPLE_CAP,
    }
    operation: dict[str, JsonValue] = {
        "kind": "tts_realtime",
        "deployment_id": _DEPLOYMENT,
        "workspace_id": identity.workspace_id,
        "session_id": _SESSION,
        "connection_id": _CONNECTION,
        "stream_epoch": 1,
        "stage_roles": {identity.stage_id: "tts_talker"},
        "submit_command_digests": {identity.stage_id: identity.command_digest},
        "session_command": session_command,
        "limits": limits,
    }
    digest = command_digest(operation)
    db.query(
        "INSERT INTO speech_binding_families (binding_id, latest_revision) VALUES ('tts-test','1')"
    )
    db.query(
        "INSERT INTO speech_binding_commands "
        "(key_digest,binding_id,document_version,intent_json,request_digest) "
        "VALUES (%s,'tts-test',1,'{}',%s)",
        (_SYNTHETIC_DIGEST, _SYNTHETIC_DIGEST),
    )
    db.query(
        "INSERT INTO speech_binding_revisions (binding_id,revision,revision_id,key_digest,"
        "document_version,definition_json,definition_digest,request_digest,created_at_us) "
        "VALUES ('tts-test','1',%s,%s,1,'{}',%s,%s,1)",
        (identity.binding_revision_id, _SYNTHETIC_DIGEST, _SYNTHETIC_DIGEST, _SYNTHETIC_DIGEST),
    )
    db.query(
        "UPDATE resource_pools SET owner_id='owner-test', owner_state='active', fencing_token=%s, "
        "owner_expires_at_us=%s WHERE pool_id=%s",
        (identity.fencing_token, to_epoch_us(expires), identity.pool_id),
    )
    db.query(
        "INSERT INTO admission_operations (operation_id,workspace_id,request_digest,"
        "request_document,initial_attempt_id,current_attempt_id,recorded_at_us) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (
            identity.operation_id,
            identity.workspace_id,
            digest,
            canonical_json(operation),
            identity.attempt_id,
            identity.attempt_id,
            to_epoch_us(now),
        ),
    )
    db.query(
        "INSERT INTO admission_attempts (operation_id,attempt_id,workspace_id,"
        "binding_revision_id,manifest_id,recipe_digest,policy_revision_id,service_class,"
        "request_digest,required_stage_ids) VALUES (%s,%s,%s,%s,'manifest-test',%s,%s,"
        "'realtime',%s,%s)",
        (
            identity.operation_id,
            identity.attempt_id,
            identity.workspace_id,
            identity.binding_revision_id,
            _SYNTHETIC_DIGEST,
            identity.policy_revision_id,
            digest,
            json.dumps([identity.stage_id]),
        ),
    )
    db.query(
        "INSERT INTO admission_leases (lease_id,operation_id,attempt_id,stage_id,"
        "host_node_id,instance_id,instance_generation,pool_id,gateway_id,fencing_token,"
        "reserved_slots,deadline_at_us,reserved_unified_physical_memory_bytes) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,1,%s,1)",
        (
            identity.lease_id,
            identity.operation_id,
            identity.attempt_id,
            identity.stage_id,
            identity.host_node_id,
            identity.instance_id,
            identity.instance_generation,
            identity.pool_id,
            identity.gateway_id,
            identity.fencing_token,
            to_epoch_us(expires),
        ),
    )
    db.query(
        "INSERT INTO coordination_jobs (job_id,operation_id,attempt_id,initial_event_id,"
        "initial_event_digest,request_digest,bucket_no) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (
            identity.operation_id,
            identity.operation_id,
            identity.attempt_id,
            "event-realtime-tts",
            _SYNTHETIC_DIGEST,
            digest,
            int(bucket_for(identity.operation_id)),
        ),
    )
    db.query(
        "INSERT INTO speech_realtime_sessions (deployment_id,workspace_id,session_id,"
        "created_at,expires_at,request,effective_configuration,limits,command) "
        "VALUES (%s,%s,%s,%s,%s,'{}','{}',%s,%s)",
        (
            _DEPLOYMENT,
            identity.workspace_id,
            _SESSION,
            now,
            expires,
            Jsonb(limits),
            Jsonb(session_command),
        ),
    )
    db.query(
        "INSERT INTO speech_realtime_session_connections (deployment_id,session_id,connection_id,"
        "stream_epoch,operation_id,attempt_id,admission_request_digest,admitted_at) "
        "VALUES (%s,%s,%s,1,%s,%s,%s,%s)",
        (
            _DEPLOYMENT,
            _SESSION,
            _CONNECTION,
            identity.operation_id,
            identity.attempt_id,
            digest,
            now,
        ),
    )
    # The foundation already holds one synthetic lease. Account for this second lease.
    db.query("UPDATE workspace_quotas SET held_attempts=held_attempts+1")
    db.query("UPDATE engine_instances SET held_slots=held_slots+1")
    db.query(
        "UPDATE host_nodes "
        "SET held_unified_physical_memory_bytes=held_unified_physical_memory_bytes+1"
    )
    output_stream_id = derived_output_stream_id(identity.operation_id, identity.attempt_id)
    return SubmitRequest(identity, command, output_stream_id)


@dataclass(frozen=True)
class PreparedStream:
    request: SubmitRequest
    opening: RealtimeStreamIdentity
    ingress: GatewayIngress
    ledger: PostgresSubmissionLedger
    owner: ProcessIngressOwnership

    def processor(
        self,
        port: int,
        *,
        ledger: PostgresSubmissionLedger | None = None,
        policy: TtsPolicy = _POLICY,
    ) -> RealtimeTtsProcessor:
        identity = self.request.identity
        endpoint = VllmTtsEndpoint(
            address="127.0.0.1",
            port=port,
            served_model="synthetic-tts",
            binding_revision_id=identity.binding_revision_id,
            bearer_token=_TOKEN,
            execution_target=RealtimeTtsExecutionTarget(
                identity.host_node_id,
                identity.gateway_id,
                identity.pool_id,
                identity.instance_id,
                identity.instance_generation,
                identity.binding_revision_id,
            ),
        )
        return RealtimeTtsProcessor(self.ingress, ledger or self.ledger, endpoint, policy, _VOICE)


@pytest.fixture
def prepared(foundation: Foundation, tmp_path: Path) -> Iterator[PreparedStream]:
    request = _seed_admission(foundation)
    identity = request.identity
    db = foundation.database
    for grant in (
        *gateway_binding_barrier_grants(db.schema, foundation.gateway_role),
        *gateway_abort_grants(db.schema, foundation.gateway_role),
        *gateway_realtime_fence_grants(db.schema, foundation.gateway_role),
        *gateway_realtime_stream_claim_grants(db.schema, foundation.gateway_role),
        *realtime_tts_profile_grants(db.schema, foundation.gateway_role),
        *gateway_realtime_tts_unit_grants(db.schema, foundation.gateway_role),
    ):
        db.query(grant)
    opening = RealtimeStreamIdentity(
        identity.submit_intent_id,
        identity.operation_id,
        identity.attempt_id,
        _CONNECTION,
        1,
        identity.fencing_token,
    )
    owner = ProcessIngressOwnership(
        tmp_path, node_id=identity.host_node_id, gateway_id=identity.gateway_id
    )
    pool = new_pool(foundation)
    try:
        ingress = GatewayIngress(owner)
        ledger = PostgresSubmissionLedger(pool, enforce_binding_barrier=True)
        preparation = RealtimeStreamPreparation(ingress, ledger)
        original = preparation.prepare(request)
        assert not original.idempotent_replay
        assert preparation.prepare(request).intent == original.intent
        yield PreparedStream(request, opening, ingress, ledger, owner)
    finally:
        pool.close()
        owner.close()


@dataclass(frozen=True)
class NativeRequest:
    request_id: str
    body: dict[str, Any]


@asynccontextmanager
async def _native(
    respond: Callable[[asyncio.StreamWriter, NativeRequest], Awaitable[None]],
    *,
    retirement: Callable[[str], bool | None] = lambda _: None,
) -> AsyncIterator[tuple[int, list[NativeRequest]]]:
    requests: list[NativeRequest] = []
    handlers: list[asyncio.Task[None]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line, *lines = (await reader.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
            headers = dict(line.decode().split(": ", 1) for line in lines)
            headers = {name.lower(): value for name, value in headers.items()}
            assert headers["authorization"] == "Bearer " + _TOKEN
            if request_line.startswith(b"GET "):
                method, path, version = request_line.decode("ascii").split(" ")
                assert (method, version) == ("GET", "HTTP/1.1")
                prefix, suffix = "/v1/nexus/realtime-tts/units/", "/retirement"
                assert path.startswith(prefix) and path.endswith(suffix)
                request_id = path[len(prefix) : -len(suffix)]
                known = any(request.request_id == request_id for request in requests)
                body = json.dumps(
                    {"request_id": request_id, "retired": retirement(request_id) if known else None}
                ).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    b"Cache-Control: no-store\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
                return
            request = NativeRequest(
                headers["x-request-id"],
                json.loads(await reader.readexactly(int(headers["content-length"]))),
            )
            requests.append(request)
            assert request_line == b"POST /v1/audio/speech HTTP/1.1"
            assert headers["accept"] == "text/event-stream"
            await respond(writer, request)
        finally:
            writer.close()
            await writer.wait_closed()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handlers.append(asyncio.create_task(handle(reader, writer)))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        try:
            yield server.sockets[0].getsockname()[1], requests
        finally:
            if handlers:
                await asyncio.wait_for(asyncio.gather(*handlers), timeout=5)


def _sse_response(request: NativeRequest) -> bytes:
    return (
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        f"X-Request-ID: {request.request_id}\r\nConnection: close\r\n\r\n"
    ).encode()


def _intervals(foundation: Foundation) -> list[tuple[int, int]]:
    rows = foundation.database.query(
        "SELECT sample_start,sample_end FROM output_sample_intervals "
        "WHERE submit_intent_id='submit-realtime-tts' AND meter_kind='generated' "
        "ORDER BY sample_start"
    )
    return [(row["sample_start"], row["sample_end"]) for row in rows]


def _assert_native_intent(foundation: Foundation, request: NativeRequest) -> None:
    [unit] = foundation.database.query("SELECT * FROM gateway_realtime_tts_units")
    assert (
        unit["submit_intent_id"],
        unit["stream_id"],
        unit["stream_epoch"],
        unit["request_id"],
    ) == (
        "submit-realtime-tts",
        _CONNECTION,
        1,
        request.request_id,
    )
    assert unit["text_seq"] == unit["start_sample"] == 0
    document = unit["request_document"]
    assert unit["request_digest"] == "sha256:" + sha256(document.encode()).hexdigest()
    frozen = json.loads(document)
    assert frozen["text"] == _TEXT and frozen["served_model"] == "synthetic-tts"
    assert frozen["policy"]["max_audio_ms"] == _MAX_OUTPUT_MS
    assert request.body == {
        "model": "synthetic-tts",
        "input": _TEXT,
        "voice": _VOICE.native_speaker_id,
        "task_type": "CustomVoice",
        "response_format": "pcm",
        "sample_rate": _SAMPLE_RATE,
        "speed": 1.0,
        "stream_format": "sse",
        "language": "English",
    }


def _claim(processor: RealtimeTtsProcessor, opening: RealtimeStreamIdentity) -> RealtimeTtsClaim:
    return processor.claim(
        opening,
        pcm_sample_rate_hz=_SAMPLE_RATE,
        input_credit_codepoints=_CREDIT,
        max_message_bytes=_MAX_MESSAGE,
    )


async def test_tcp_pcm_is_metered_before_delivery_and_terminal_is_immutable(
    foundation: Foundation,
    prepared: PreparedStream,
) -> None:
    first_delivered = asyncio.Event()
    finish = asyncio.Event()
    budgets = counters(foundation)
    db = foundation.database

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        _assert_native_intent(foundation, request)
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK))
        await writer.drain()
        await finish.wait()
        writer.write(_speech_pcm(_CHUNK) + SPEECH_DONE)
        await writer.drain()

    played: list[bytes] = []

    async def on_pcm(start_sample: int, pcm: bytes) -> None:
        played.append(pcm)
        assert start_sample == (len(played) - 1) * (_SAMPLE_CAP // 2)
        assert pcm == _CHUNK
        assert _intervals(foundation) == [(0, 1200), (1200, 2400)][: len(played)]
        first_delivered.set()

    async with _native(respond) as (port, calls):
        processor = prepared.processor(port)
        with pytest.raises(InvalidExecutionRequestError):
            _claim(processor, replace(prepared.opening, stream_epoch=2))
        drifted = prepared.processor(port, policy=replace(_POLICY, timeout_seconds=4))
        with pytest.raises(InvalidExecutionRequestError, match="policy differs from admission"):
            _claim(drifted, prepared.opening)
        assert db.query("SELECT * FROM gateway_realtime_stream_claims") == []
        claim = _claim(processor, prepared.opening)
        assert claim.request == prepared.request
        with pytest.raises(SubmitIntentConflictError):
            _claim(processor, prepared.opening)
        notification = asyncio.create_task(first_delivered.wait())
        task = asyncio.create_task(
            processor.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=on_pcm)
        )
        try:
            done, _ = await asyncio.wait(
                (task, notification),
                return_when=asyncio.FIRST_COMPLETED,
                timeout=5,
            )
            if task in done:
                await task
            assert notification in done, "Native PCM did not reach the consumer before its terminal"
            assert played == [_CHUNK]
            assert not task.done()
            assert db.query("SELECT * FROM gateway_realtime_tts_unit_terminals") == []
            assert db.query("SELECT * FROM execution_stop_evidence") == []
            assert counters(foundation) == budgets
            finish.set()
            result = await asyncio.wait_for(task, timeout=5)
        finally:
            finish.set()
            notification.cancel()
            task.cancel()
            await asyncio.gather(notification, task, return_exceptions=True)

        assert result.request_id == calls[0].request_id
        assert result.sample_count == _SAMPLE_CAP and result.sample_rate_hz == _SAMPLE_RATE
        [terminal] = db.query("SELECT * FROM gateway_realtime_tts_unit_terminals")
        assert terminal["sample_count"] == _SAMPLE_CAP and terminal["text_seq"] == 0
        assert terminal["submit_intent_id"] == prepared.opening.submit_intent_id
        restarted = prepared.processor(port)
        with pytest.raises(SubmitIntentConflictError):
            await restarted.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=on_pcm)
        with pytest.raises(OutputLimitExceededError):
            await restarted.synthesize(claim, text_seq=1, text=_TEXT, on_pcm=on_pcm)
        assert len(calls) == 1
        assert db.query("SELECT * FROM gateway_realtime_tts_unit_terminals") == [terminal]

    with foundation.connection("gateway") as gateway:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            gateway.execute("UPDATE gateway_realtime_tts_units SET text_seq=1 WHERE FALSE")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            gateway.execute("DELETE FROM gateway_realtime_tts_unit_terminals WHERE FALSE")
    with (
        foundation.connection("speech") as speech,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        speech.execute("SELECT request_document FROM gateway_realtime_tts_units")

    assert _intervals(foundation) == [(0, 1200), (1200, 2400)]
    assert played == [_CHUNK, _CHUNK]
    assert db.query("SELECT * FROM execution_stop_evidence") == []
    assert counters(foundation) == budgets
    parent = prepared.ledger.get(prepared.opening.submit_intent_id)
    assert parent is not None and parent.generated_pcm_samples == _SAMPLE_CAP


@pytest.mark.parametrize("lane_cancel", [True, False], ids=["lane-cancel", "session-drain"])
async def test_buffered_pcm_rechecks_the_lane_fence_on_new_credit(
    foundation: Foundation, prepared: PreparedStream, lane_cancel: bool
) -> None:
    db = foundation.database
    identity = prepared.request.identity
    budgets = counters(foundation)
    first_frame = asyncio.Event()
    frames: list[bytes] = []

    async def receive() -> Message:
        return {"type": "websocket.connect"}

    async def send(message: Message) -> None:
        if message["type"] == "websocket.send":
            frames.append(message["bytes"])
            first_frame.set()

    socket = WebSocket({"type": "websocket"}, receive, send)
    await socket.accept()

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK) + SPEECH_DONE)
        await writer.drain()

    def fence() -> None:
        with db.admin.transaction():
            db.query(
                LOCK_ADMISSION_ATTEMPT.replace("?", "%s"),
                (identity.operation_id, identity.attempt_id),
            )
            if lane_cancel:
                db.query(
                    "INSERT INTO speech_realtime_tts_cancellations "
                    "(deployment_id, session_id, connection_id, stream_epoch, operation_id, "
                    "attempt_id, lease_id, workspace_id, requested_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        _DEPLOYMENT,
                        _SESSION,
                        prepared.opening.stream_id,
                        prepared.opening.stream_epoch,
                        identity.operation_id,
                        identity.attempt_id,
                        identity.lease_id,
                        identity.workspace_id,
                        datetime.now(UTC),
                    ),
                )
            else:
                db.query(
                    "INSERT INTO speech_realtime_session_closures "
                    "(deployment_id, session_id, close_mode, close_source, requested_at) "
                    "VALUES (%s, %s, 'drain', 'cancel', %s)",
                    (_DEPLOYMENT, _SESSION, datetime.now(UTC)),
                )

    async with _native(respond) as (port, calls):
        processor = prepared.processor(port)
        # One sample of credit leaves the rest of the metered packet buffered.
        claim = replace(_claim(processor, prepared.opening), output_credit_samples=1)
        sample_count = len(_CHUNK) // 2
        events = StreamEvents(socket, claim.opening, claim.max_message_bytes)
        output = _PcmOutput(claim, events, partial(processor.ensure_active, claim))
        task = asyncio.create_task(
            processor.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=output.emit)
        )
        try:
            async with asyncio.timeout(5):
                await first_frame.wait()
                assert _intervals(foundation) == [(0, sample_count)]
                assert len(frames) == 1
                await asyncio.to_thread(fence)
                await output.acknowledge(1, sample_count)
                if lane_cancel:
                    with pytest.raises(GatewayBarrierFencedError, match="durable TTS cancellation"):
                        await task
                else:
                    assert (await task).sample_count == sample_count
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert len(calls) == 1

    assert len(frames) == (1 if lane_cancel else 2)
    assert db.query("SELECT * FROM execution_stop_evidence") == []
    assert counters(foundation) == budgets


@pytest.mark.parametrize(
    "overflow", [False, True], ids=["lost-native-response", "one-sample-over-cap"]
)
async def test_dispatched_unit_without_trustworthy_terminal_never_sends_again(
    foundation: Foundation,
    prepared: PreparedStream,
    overflow: bool,
    tmp_path: Path,
) -> None:
    budgets = counters(foundation)

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        _assert_native_intent(foundation, request)
        if overflow:
            writer.write(
                _sse_response(request)
                + _speech_pcm(_CHUNK)
                + _speech_pcm(_CHUNK)
                + _speech_pcm(b"\x01\x00")
                + SPEECH_DONE
            )
            await writer.drain()

    delivered: list[tuple[int, bytes]] = []

    async def on_pcm(offset: int, pcm: bytes) -> None:
        delivered.append((offset, pcm))

    async with _native(respond) as (port, calls):
        processor = prepared.processor(port)
        claim = _claim(processor, prepared.opening)
        with pytest.raises(TtsCallError) as failure:
            await processor.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=on_pcm)
        assert failure.value.request_may_have_run
        assert failure.value.code is (
            TtsFailure.OUTPUT_LIMIT_EXCEEDED if overflow else TtsFailure.TRANSPORT_UNKNOWN
        )
        [accepted] = calls
        prepared.owner.close()
        identity = prepared.request.identity
        owner = ProcessIngressOwnership(
            tmp_path, node_id=identity.host_node_id, gateway_id=identity.gateway_id
        )
        pool = new_pool(foundation)
        try:
            replacement = replace(
                prepared,
                ingress=GatewayIngress(owner),
                ledger=PostgresSubmissionLedger(pool, enforce_binding_barrier=True),
                owner=owner,
            )
            restarted = replacement.processor(port)
            with pytest.raises(ExecutionCleanupPendingError):
                _claim(restarted, prepared.opening)
            with pytest.raises(SubmitIntentConflictError):
                await restarted.synthesize(claim, text_seq=0, text=_TEXT, on_pcm=on_pcm)
            with pytest.raises(ExecutionCleanupPendingError):
                await restarted.synthesize(claim, text_seq=1, text=_TEXT, on_pcm=on_pcm)
            unfinished = replacement.ledger.list_unfinished(
                gateway_id=identity.gateway_id, host_node_id=identity.host_node_id, limit=10
            )
            assert identity.submit_intent_id not in {
                item.identity.submit_intent_id for item in unfinished
            }
            abort = ExecutionAbortService(
                ingress=replacement.ingress,
                ledger=replacement.ledger,
                abort=None,
                is_realtime_tts=replacement.ledger.is_realtime_tts_submit,
                durable_abort_enabled=True,
            )
            request = AbortExecutionRequest(
                identity.submit_intent_id,
                identity.operation_id,
                identity.attempt_id,
                identity.fencing_token,
                "client_cancelled",
                500,
            )
            assert abort.abort(request) is not None
            with pytest.raises(GatewayBarrierFencedError, match="durable abort receipt"):
                await restarted.synthesize(claim, text_seq=1, text=_TEXT, on_pcm=on_pcm)
        finally:
            pool.close()
            owner.close()
        assert calls == [accepted]

    assert delivered == ([(0, _CHUNK), (1200, _CHUNK)] if overflow else [])
    assert _intervals(foundation) == ([(0, 1200), (1200, 2400)] if overflow else [])
    assert foundation.database.query("SELECT * FROM gateway_realtime_tts_unit_terminals") == []
    assert foundation.database.query("SELECT * FROM execution_stop_evidence") == []
    assert counters(foundation) == budgets
    [intent] = foundation.database.query("SELECT * FROM gateway_realtime_tts_units")
    assert intent["request_id"] == accepted.request_id


async def test_committed_unit_with_lost_ledger_ack_never_grants_another_native_send(
    foundation: Foundation,
    prepared: PreparedStream,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    budgets = counters(foundation)

    async def respond(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        writer.write(_sse_response(request) + _speech_pcm(_CHUNK) + SPEECH_DONE)
        await writer.drain()

    async def no_pcm(_: int, __: bytes) -> None:
        pytest.fail("PCM escaped an unacknowledged native send reservation")

    async with _native(respond) as (port, calls):
        claim = _claim(prepared.processor(port), prepared.opening)
        pool = new_pool(foundation)
        real_connection = pool.connection

        @contextmanager
        def lose_ack(*, timeout: float) -> Iterator[GatewayConnection]:
            with real_connection(timeout=timeout) as connection:
                yield connection
            raise psycopg.OperationalError("synthetic loss after committing the TTS unit")

        try:
            independent = PostgresSubmissionLedger(pool, enforce_binding_barrier=True)
            with monkeypatch.context() as fault:
                fault.setattr(pool, "connection", lose_ack)
                fault.setattr(
                    prepared.ledger, "begin_realtime_tts_unit", independent.begin_realtime_tts_unit
                )
                with pytest.raises(SubmissionOutcomeUnknownError):
                    await prepared.processor(port).synthesize(
                        claim, text_seq=0, text=_TEXT, on_pcm=no_pcm
                    )
        finally:
            pool.close()

        [intent] = foundation.database.query("SELECT * FROM gateway_realtime_tts_units")
        assert intent["submit_intent_id"] == prepared.opening.submit_intent_id
        assert not calls
        with pytest.raises(SubmitIntentConflictError):
            await prepared.processor(port).synthesize(claim, text_seq=0, text=_TEXT, on_pcm=no_pcm)
        assert not calls
    assert foundation.database.query("SELECT * FROM gateway_realtime_tts_units") == [intent]
    assert foundation.database.query("SELECT * FROM gateway_realtime_tts_unit_terminals") == []
    assert foundation.database.query("SELECT * FROM execution_stop_evidence") == []
    assert not _intervals(foundation)
    assert counters(foundation) == budgets
