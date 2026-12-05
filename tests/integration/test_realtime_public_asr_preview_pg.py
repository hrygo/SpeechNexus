"""Exercise precommit ASR and reviewed finalization over both TLS sockets."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from struct import pack
from threading import Event
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from speechnexus_contracts import parse
from speechnexus_contracts.realtime import parse as parse_session
from speechnexus_contracts.realtime_events import parse as parse_event
from tests.integration import test_realtime_duplex_atomic_pg as duplex_fixture
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_realtime_duplex_public_stream_pg import _target, _wait_for
from tests.integration.test_realtime_public_stream_pg import _command, _create, _public_client
from tests.integration.test_realtime_session_admission_pg import (
    _DEPLOYMENT,
    _RUNTIME_BINDING,
    _RUNTIME_REQUEST,
    AdmissionDatabase,
    ClosurePorts,
)
from tests.integration.test_realtime_session_admission_pg import (
    admission_database as admission_database,
)
from tests.integration.test_realtime_session_admission_pg import closure_ports as closure_ports
from tests.integration.test_realtime_session_admission_pg import (
    realtime_gateway_app_factory as realtime_gateway_app_factory,
)
from tests.integration.test_realtime_session_assembly_pg import _recipe, _settings
from tests.integration.test_realtime_sessions_http_pg import _PATH, _seed_reviewed_catalogue
from tests.integration.test_realtime_sessions_pg import Database
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.integration.test_realtime_tts_public_admission_pg import RealtimeTtsAdmission
from tests.integration.test_realtime_tts_public_admission_pg import (
    realtime_tts_admission as realtime_tts_admission,
)
from tests.integration.test_realtime_tts_public_stream_pg import _role
from tests.integration.test_realtime_tts_public_stream_pg import database as database
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    NativeRequest,
    _native,
    _sse_response,
)
from tests.integration.test_realtime_tts_stream_pg import _TOKEN as _TTS_TOKEN
from tests.support.runtime_controller_tls import TLSFiles, tls_files
from tests.unit.gateway.test_vllm_asr import event as native_event
from tests.unit.gateway.test_vllm_asr import response_bytes
from tests.unit.gateway.test_vllm_tts import SPEECH_DONE, _speech_pcm
from websockets.exceptions import ConnectionClosedOK
from websockets.sync.client import ClientConnection, connect
from websockets.typing import Origin

from speechnexus_backend.speech.application.realtime_session_cleanup import (
    CleanupSweep,
    RealtimeSessionCleanup,
)
from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.infrastructure.coordination_grants import (
    coordination_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_abort_intent_schema import (
    gateway_abort_grants,
    gateway_binding_barrier_grants,
)
from speechnexus_backend.speech.infrastructure.gateway_query_grants import (
    gateway_query_grants,
    gateway_query_target_grants,
)
from speechnexus_backend.speech.infrastructure.leases_postgres import PostgresLeaseTransactions
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    realtime_cleanup_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_fence_schema import (
    gateway_realtime_asr_segment_grants,
    gateway_realtime_fence_grants,
    gateway_realtime_pcm_profile_grants,
    gateway_realtime_stream_claim_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_policy import (
    PostgresRealtimeSessionPolicy,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    realtime_tts_profile_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    gateway_realtime_tts_text_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_gateway.app import create_app as create_gateway
from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrProcessorFactory
from speechnexus_gateway.domain.tts import BuiltinVoiceBinding
from speechnexus_gateway.settings import Settings as GatewaySettings

pytestmark = pytest.mark.integration

_TOKEN = "b1" * 32
_SEGMENTS = "gateway_realtime_asr_segments"
_TERMINALS = "gateway_realtime_asr_segment_terminals"
_OLD = "synthetic discarded prefix"
_FRESH = "synthetic retained prefix"
_REVIEWED = "synthetic reviewed transcript"


@dataclass(frozen=True)
class NativeResponse:
    text: str
    release_tail: Event
    extra_delta: str = ""
    release_first: Event | None = None


@dataclass(frozen=True)
class PublicSetup:
    db: AdmissionDatabase
    cleanup: RealtimeSessionCleanup
    client: httpx.Client
    tls: TLSFiles
    old: NativeResponse
    fresh: NativeResponse
    review: NativeResponse
    previews: list[str]
    reviews: list[str]


@contextmanager
def _native_asr(responses: tuple[NativeResponse, ...]) -> Iterator[tuple[int, list[str]]]:
    requests: list[str] = []
    failures: list[Exception] = []

    class Native(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            try:
                self.connection.settimeout(5)
                assert self.path == "/v1/audio/transcriptions"
                assert self.headers["Authorization"] == f"Bearer {_TOKEN}"
                request_id = self.headers["X-Request-ID"]
                assert request_id
                self.rfile.read(int(self.headers["Content-Length"]))
                response = responses[len(requests)]
                requests.append(request_id)
                first, tail = response_bytes(text=response.text).split(b"\n\n", 1)
                first += b"\n\n"
                if response.extra_delta:
                    tail = native_event([{"delta": {"content": response.extra_delta}}]) + tail
                response_id = f"transcribe-{request_id}".encode()
                first = first.replace(b"transcribe-request-1", response_id)
                tail = tail.replace(b"transcribe-request-1", response_id)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(first) + len(tail)))
                self.send_header("X-Request-ID", request_id)
                self.end_headers()
                if response.release_first is not None:
                    assert response.release_first.wait(5), (
                        "The test did not release the first preview"
                    )
                self.wfile.write(first)
                self.wfile.flush()
                assert response.release_tail.wait(10), "The test did not release the native tail"
                self.wfile.write(tail)
            except Exception as error:
                failures.append(error)

    with ThreadingHTTPServer(("127.0.0.1", 0), Native) as server, ThreadPoolExecutor(1) as executor:
        server.daemon_threads = False
        serving = executor.submit(server.serve_forever, poll_interval=0.02)
        try:
            yield server.server_port, requests
        finally:
            for response in responses:
                if response.release_first is not None:
                    response.release_first.set()
                response.release_tail.set()
            server.shutdown()
            serving.result(timeout=5)
    assert not failures, failures


def _enable_preview(path: Path) -> str:
    document = json.loads(path.read_text())
    [review] = document["stages"]
    document["stages"] = [
        {**review, "stage_id": "stage-preview", "stage_role": "asr_preview"},
        review,
    ]
    del document["recipe_digest"]
    digest = canonical_digest(document)
    _write_private(path, {**document, "recipe_digest": digest})
    return digest


def _asr_endpoint(path: Path, port: int, target: dict[str, str | int]) -> Path:
    return _write_private(
        path,
        {
            "protocol": "vllm_api_key_v1",
            "target": target,
            "address": "127.0.0.1",
            "port": port,
            "served_model": "synthetic-asr",
            "bearer_token": _TOKEN,
        },
    )


class PublicEvents:
    def __init__(self, socket: ClientConnection) -> None:
        self.socket = socket
        self.events: list[dict[str, Any]] = []
        self.pending: list[dict[str, Any]] = []
        self.accepted = 0

    def ready(self, session_id: str) -> tuple[dict[str, Any], int, int]:
        created = self.take("session.created")["session"]
        ready = self.take("nexus.session.ready")
        assert created["id"] == ready["session_id"] == session_id
        rate = created["audio"]["input"]["format"]["rate"]
        interval_ms = ready["effective_configuration"]["parameters"]["asr"]["preview_interval_ms"]
        interval = rate * interval_ms // 1000
        chunk_limit = rate * ready["limits"]["max_input_chunk_ms"] // 1000
        assert interval > 1 and chunk_limit > 0
        return ready, interval, chunk_limit

    def take(self, *kinds: str) -> dict[str, Any]:
        for index, event in enumerate(self.pending):
            if event["type"] in kinds:
                return self.pending.pop(index)
        while True:
            wire = self.socket.recv(timeout=5)
            assert isinstance(wire, str)
            event = dict(parse_event("RealtimeEvent", json.loads(wire)))
            assert event["type"] != "error", event
            self.events.append(event)
            if event["type"] in kinds:
                return event
            self.pending.append(event)

    def ack(self, event_id: str, accepted: int) -> dict[str, Any]:
        event = self.take("nexus.input.ack")
        assert event["client_event_id"] == event_id
        assert event["accepted_through_sample"] == accepted
        assert event["credit_samples"] >= accepted
        return event

    def append(self, pcm: bytes, chunk_limit: int) -> dict[str, Any]:
        assert pcm
        for offset in range(0, len(pcm), 2 * chunk_limit):
            chunk = pcm[offset : offset + 2 * chunk_limit]
            event_id = f"append-{self.accepted}"
            _command(
                self.socket,
                "input_audio_buffer.append",
                event_id,
                audio=base64.b64encode(chunk).decode("ascii"),
            )
            self.accepted += len(chunk) // 2
            ack = self.ack(event_id, self.accepted)
        return ack

    def hypothesis(self, text: str, start: int, end: int) -> dict[str, Any]:
        event = self.take(
            "nexus.transcription.hypothesis",
            "conversation.item.input_audio_transcription.completed",
            "conversation.item.input_audio_transcription.failed",
        )
        assert event["type"] == "nexus.transcription.hypothesis", event
        assert event["text"] == text and event["sample_span"] == {"start": start, "end": end}, event
        assert event["item_id"] and event["segment_id"] and event["operation_id"]
        return event


def _operation(client: httpx.Client, operation_id: str) -> dict[str, Any]:
    reply = client.get(f"/v1/nexus/operations/{operation_id}")
    assert reply.status_code == 200, reply.text
    return dict(parse("Operation", reply.json()))


def _leases(db: AdmissionDatabase) -> dict[str, dict[str, Any]]:
    return {lease["lease_id"]: lease for lease in db.rows("admission_leases")}


@pytest.fixture
def asr_serving(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[PublicSetup]:
    db = admission_database
    recipe = tmp_path / "qualified-asr.json"
    _recipe(recipe, db.now, db.now + timedelta(minutes=5))
    _enable_preview(recipe)
    old = NativeResponse(_OLD, Event(), " late discarded suffix")
    fresh = NativeResponse(_FRESH, Event())
    review = NativeResponse(_REVIEWED, Event())
    target: dict[str, str | int] = {
        "host_node_id": _RUNTIME_BINDING.target_node_id,
        "gateway_id": _RUNTIME_BINDING.gateway_id,
        "pool_id": _RUNTIME_BINDING.pool_id,
        "instance_id": _RUNTIME_REQUEST.instance_id,
        "instance_generation": _RUNTIME_REQUEST.instance_generation,
        "binding_revision_id": _RUNTIME_BINDING.binding_revision_id,
    }
    tls = tls_files(tmp_path / "tls")
    with (
        _role(db.database, "public_preview") as (role, dsn),
        _native_asr((old, fresh)) as (preview_port, previews),
        _native_asr((review,)) as (review_port, reviews),
    ):
        for grant in realtime_session_grants(db.database.schema, role):
            db.database.admin.execute(grant)
        with monkeypatch.context() as environment:
            environment.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
            environment.setenv(
                "SPEECHNEXUS_GATEWAY_REALTIME_ASR_PREVIEW_ENDPOINT_FILE",
                str(_asr_endpoint(tmp_path / "preview.json", preview_port, target)),
            )
            environment.setenv(
                "SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE",
                str(_asr_endpoint(tmp_path / "review.json", review_port, target)),
            )
            gateway = realtime_gateway_app_factory(None)
        settings = _settings(db.database, dsn.get_secret_value(), recipe)
        cleanup = RealtimeSessionCleanup(
            db.store(database_clock=True), closure_ports.leases, deployment_id=_DEPLOYMENT
        )
        with _public_client(settings, gateway, tls) as client:
            yield PublicSetup(db, cleanup, client, tls, old, fresh, review, previews, reviews)


def test_public_asr_previews_before_commit_and_fences_cleared_native_tail(
    asr_serving: PublicSetup,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = logging.getLogger("uvicorn.error.speechnexus.realtime_asr")
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    db, cleanup, client = asr_serving.db, asr_serving.cleanup, asr_serving.client
    previews, reviews = asr_serving.previews, asr_serving.reviews
    url, session = _create(client)
    session_id = session["id"]
    assert db.store(database_clock=True).get(_DEPLOYMENT, session_id).plan.command[
        "stage_roles"
    ] == ["asr_preview", "asr_review"]
    assert not _leases(db)

    origin = Origin(str(client.base_url).rstrip("/"))
    with connect(url, ssl=asr_serving.tls.client_context(), origin=origin, proxy=None) as socket:
        wire = PublicEvents(socket)
        ready, interval, chunk_limit = wire.ready(session_id)
        original_leases = _leases(db)
        assert {lease["stage_id"] for lease in original_leases.values()} == {
            "stage-preview",
            "stage-review",
        }
        assert {lease["lease_state"] for lease in original_leases.values()} == {"reserved"}
        [attempt] = db.rows("admission_attempts")
        assert {lease["attempt_id"] for lease in original_leases.values()} == {
            attempt["attempt_id"]
        }

        old_pcm = pack("<h", -1089) * interval
        fresh_pcm = pack("<h", 1631) * interval
        wire.append(old_pcm[:-2], chunk_limit)
        assert not previews and not reviews
        wire.append(old_pcm[-2:], chunk_limit)
        discarded = wire.hypothesis(_OLD, 0, interval)
        operation_id = discarded["operation_id"]
        operation = _operation(client, operation_id)
        assert (operation["session_id"], operation["status"], operation["cleanup_state"]) == (
            session_id,
            "running",
            "pending",
        )
        assert len(previews) == 1 and not reviews and db.rows(_TERMINALS) == []

        _command(socket, "input_audio_buffer.clear", "clear-old")
        cleared = wire.take("input_audio_buffer.cleared")
        wire.ack("clear-old", interval)

        # Replay while fresh PCM is buffered below the next preview threshold.
        fresh_credit = wire.append(fresh_pcm[:2], chunk_limit)["credit_samples"]
        _command(socket, "input_audio_buffer.clear", "clear-old")
        assert wire.take("input_audio_buffer.cleared") == cleared
        assert wire.ack("clear-old", interval + 1)["credit_samples"] == fresh_credit
        wire.append(fresh_pcm[2:], chunk_limit)
        asr_serving.old.release_tail.set()
        retained = wire.hypothesis(_FRESH, interval, 2 * interval)
        asr_serving.fresh.release_tail.set()
        assert retained["operation_id"] == operation_id
        assert retained["item_id"] != discarded["item_id"]
        assert retained["segment_id"] != discarded["segment_id"]
        assert len(previews) == 2 and not reviews

        _command(socket, "input_audio_buffer.commit", "commit-fresh")
        committed = wire.take("input_audio_buffer.committed")
        segment = wire.take("nexus.transcription.segment_closed")
        wire.ack("commit-fresh", 2 * interval)
        assert committed["item_id"] == retained["item_id"]
        assert committed.get("previous_item_id") is None
        assert {
            key: segment[key] for key in ("operation_id", "item_id", "segment_id", "sample_span")
        } == {
            key: retained[key] for key in ("operation_id", "item_id", "segment_id", "sample_span")
        }
        asr_serving.review.release_tail.set()
        completed = wire.take("conversation.item.input_audio_transcription.completed")
        assert completed["item_id"] == committed["item_id"]
        assert completed["transcript"] == _REVIEWED

        assert not db.rows("execution_stop_evidence")
        assert all(row["budget_released_at_us"] is None for row in _leases(db).values())
        _command(socket, "nexus.session.close", "drain-asr", mode="drain")
        _wait_for(
            lambda: cleanup.run_once(limit=1) == (CleanupSweep(session_id, "settled"),),
            "The original preview and review leases did not settle",
        )
        done = wire.take("nexus.operation.done")
        assert (done["operation_id"], done["kind"], done["status"], done["cleanup_state"]) == (
            operation_id,
            "asr",
            "succeeded",
            "complete",
        )
        closed = wire.take("nexus.session.closed")
        assert [operation["operation_id"] for operation in closed["operations"]] == [operation_id]
        with pytest.raises(ConnectionClosedOK):
            socket.recv(timeout=5)
        for event_type, expected_count in (
            ("nexus.operation.done", 1),
            ("conversation.item.input_audio_transcription.completed", 1),
        ):
            assert sum(event["type"] == event_type for event in wire.events) == expected_count
        assert all(
            event["type"] != "nexus.transcription.hypothesis"
            or event["seq"] <= discarded["seq"]
            or (event["segment_id"], event["item_id"])
            == (retained["segment_id"], retained["item_id"])
            for event in wire.events
        )

    released = _leases(db)
    assert set(released) == set(original_leases)
    assert all(
        row["lease_state"] == "released" and row["budget_released_at_us"] is not None
        for row in released.values()
    )
    [instance] = db.rows("engine_instances")
    assert instance["held_slots"] == instance["quarantined_slots"] == 0
    [quota] = db.rows("workspace_quotas")
    assert quota["held_attempts"] == quota["quarantined_attempts"] == 0
    submits = {row["submit_intent_id"]: row for row in db.rows("submit_intents")}
    assert len(submits) == 2 and {row["lease_id"] for row in submits.values()} == set(released)
    assert {row["execution_state"] for row in submits.values()} == {"succeeded"}
    assert {row["submit_intent_id"] for row in db.rows("execution_stop_evidence")} == set(submits)
    assert _operation(client, operation_id)["status"] == "succeeded"
    assert client.get(f"{_PATH}/{session_id}").json()["status"] == "closed"
    assert len(previews) == 2 and len(reviews) == 1
    segments = {row["native_request_id"]: row for row in db.rows(_SEGMENTS)}
    assert set(segments) == set(previews + reviews)
    for stage, request_ids in (("stage-preview", previews), ("stage-review", reviews)):
        for request_id in request_ids:
            lease_id = submits[segments[request_id]["submit_intent_id"]]["lease_id"]
            assert released[lease_id]["stage_id"] == stage
    assert {row["engine_request_id"] for row in db.rows(_TERMINALS)} == {
        f"transcribe-{request_id}" for request_id in previews + reviews
    }
    assert [segments[request]["wire_pcm_digest"] for request in previews + reviews] == [
        "sha256:" + sha256(pcm).hexdigest() for pcm in (old_pcm, fresh_pcm, fresh_pcm)
    ]
    marker = "realtime_asr_first_preview "
    observations = [
        json.loads(record.getMessage().removeprefix(marker))
        for record in caplog.records
        if record.name == logger.name and record.getMessage().startswith(marker)
    ]
    assert len(observations) == 2
    for sequence, sample in enumerate(observations):
        assert sample.pop("latency_ns") > 0
        assert sample == {
            "session_id": session_id,
            "operation_id": operation_id,
            "attempt_id": attempt["attempt_id"],
            "stream_epoch": ready["stream_epoch"],
            "submit_intent_id": segments[previews[sequence]]["submit_intent_id"],
            "segment_seq": sequence,
            "window_samples": interval,
            "preview_samples": interval,
            "outcome": "written",
        }


async def test_duplex_plays_tts_while_native_asr_preview_awaits_commit(
    realtime_tts_admission: RealtimeTtsAdmission,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(
            duplex_fixture,
            "_ASR_PLAN",
            replace(duplex_fixture._ASR_PLAN, realtime_reserved_slots=2),
        )

        def seed_both(database: Database, *, stage_roles: tuple[str, ...]) -> None:
            assert stage_roles == ("asr_review",)
            _seed_reviewed_catalogue(database)

        patch.setattr(duplex_fixture, "_seed_reviewed_catalogue", seed_both)
        duplex = duplex_fixture._duplex(
            setup=realtime_tts_admission, recipes=tmp_path, shared_host=True
        )
    asr_recipe, tts_recipe, duplex_recipe = duplex.recipe_paths
    duplex_document = json.loads(duplex_recipe.read_text())
    duplex_document["asr_recipe_digest"] = _enable_preview(asr_recipe)
    _write_private(duplex_recipe, duplex_document)
    asr_target, tts_target = _target(duplex, "asr"), _target(duplex, "tts")
    db = duplex.setup.database
    schema = db.schema
    tls = tls_files(tmp_path / "duplex-tls")
    first_outputs = Event()
    prefix = NativeResponse(_FRESH, Event(), release_first=first_outputs)
    review = NativeResponse(_REVIEWED, Event())
    finish_tts, retired_tts = Event(), Event()
    text, utterance_id = "synthetic speech", "synthetic-utterance"

    async def speak(writer: asyncio.StreamWriter, request: NativeRequest) -> None:
        assert request.body["input"] == text
        writer.write(_sse_response(request))
        await writer.drain()
        assert await asyncio.to_thread(first_outputs.wait, 5), (
            "The test did not release the first PCM"
        )
        writer.write(_speech_pcm(_CHUNK))
        await writer.drain()
        assert await asyncio.to_thread(finish_tts.wait, 10), "The test did not release TTS"
        writer.write(SPEECH_DONE)
        await writer.drain()
        retired_tts.set()

    with (
        _role(db, "duplex_preview_api") as (api, api_dsn),
        _role(db, "duplex_preview_writer") as (writer, writer_dsn),
        _role(db, "duplex_preview_reader") as (reader, reader_dsn),
        _role(db, "duplex_preview_cleanup") as (cleaner, cleanup_dsn),
        _native_asr((prefix,)) as (preview_port, previews),
        _native_asr((review,)) as (review_port, reviews),
    ):
        for grant in (
            *realtime_session_grants(schema, api),
            *realtime_cleanup_grants(schema, cleaner),
            *coordination_runtime_grants(schema, speech_role=db.role, gateway_role=writer),
            *gateway_query_target_grants(schema, writer),
            *gateway_query_grants(schema, reader),
            *gateway_binding_barrier_grants(schema, writer),
            *gateway_abort_grants(schema, writer),
            *gateway_realtime_fence_grants(schema, writer),
            *gateway_realtime_stream_claim_grants(schema, writer),
            *gateway_realtime_pcm_profile_grants(schema, writer),
            *gateway_realtime_asr_segment_grants(schema, writer),
            *realtime_tts_profile_grants(schema, writer),
            *gateway_realtime_tts_unit_grants(schema, writer),
            *gateway_realtime_tts_text_grants(schema, writer),
        ):
            db.admin.execute(grant)
        settings = _settings(db, api_dsn.get_secret_value(), asr_recipe).model_copy(
            update={
                "realtime_tts_enabled": "true",
                "realtime_tts_recipe_file": tts_recipe,
                "realtime_duplex_recipe_file": duplex_recipe,
                "realtime_deployment_id": duplex.setup.deployment_id,
                "capability_default_workspace_id": duplex.intent.request["workspace_id"],
            }
        )
        async with _native(speak, retirement=lambda _: retired_tts.is_set()) as (port, tts_calls):
            endpoint = _write_private(
                tmp_path / "duplex-tts-endpoint.json",
                {
                    "protocol": "vllm_api_key_v1",
                    "target": tts_target,
                    "address": "127.0.0.1",
                    "port": port,
                    "served_model": "synthetic-tts",
                    "bearer_token": _TTS_TOKEN,
                },
            )
            pins = duplex.recipe.tts.tts
            assert pins is not None
            policy = duplex.setup.tts_policy
            voice = BuiltinVoiceBinding(
                pins.voice_id, pins.voice_revision, pins.voice_revision_id, policy.voice
            )
            config = _write_private(
                tmp_path / "duplex-tts.json",
                {
                    "protocol": "realtime_tts_v1",
                    "controlled_endpoint_file": str(endpoint),
                    "tts_policy": asdict(policy),
                    "builtin_voice_binding": asdict(voice),
                },
            )
            with monkeypatch.context() as environment:
                environment.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
                gateway = create_gateway(
                    settings=GatewaySettings(
                        _env_file=None,
                        control_database_url=writer_dsn,
                        control_query_database_url=reader_dsn,
                        control_schema=schema,
                        node_id=str(asr_target["host_node_id"]),
                        gateway_id=str(asr_target["gateway_id"]),
                        component_token=SecretStr(TOKEN),
                        ingress_lock_directory=tmp_path,
                        realtime_tts_config_file=config,
                        realtime_asr_preview_endpoint_file=_asr_endpoint(
                            tmp_path / "duplex-preview.json", preview_port, asr_target
                        ),
                        realtime_asr_endpoint_file=_asr_endpoint(
                            tmp_path / "duplex-review.json", review_port, asr_target
                        ),
                    )
                )

            def observe_duplex() -> tuple[str, str, str, int]:
                with _public_client(settings, gateway, tls) as client:
                    for component in ("realtime_duplex", "realtime_asr", "realtime_tts"):
                        logger = logging.getLogger(f"uvicorn.error.speechnexus.{component}")
                        caplog.set_level(logging.INFO, logger=logger.name)
                        monkeypatch.setattr(logger, "handlers", [caplog.handler])
                        monkeypatch.setattr(logger, "propagate", False)
                    created = client.post(_PATH, json=duplex.intent.request)
                    assert created.status_code == 201, created.text
                    session = parse_session("RealtimeSession", created.json())
                    origin = str(client.base_url).rstrip("/")
                    connection_url = session["connection_url"]
                    assert connection_url
                    url = origin.replace("https://", "wss://", 1) + connection_url
                    with connect(
                        url, ssl=tls.client_context(), origin=Origin(origin), proxy=None
                    ) as socket:
                        wire = PublicEvents(socket)
                        ready, interval, chunk_limit = wire.ready(session["id"])
                        assert set(ready["effective_configuration"]["models"]) == {"asr", "tts"}

                        _command(
                            socket, "nexus.tts.start", "speak-start", utterance_id=utterance_id
                        )
                        tts_id = wire.take("nexus.tts.started")["operation_id"]
                        _command(
                            socket,
                            "nexus.tts.append_text",
                            "speak-text",
                            utterance_id=utterance_id,
                            text_seq=1,
                            text=text,
                        )
                        assert wire.take("nexus.tts.text_ack")["operation_id"] == tts_id
                        _command(
                            socket,
                            "nexus.tts.finish_text",
                            "speak-finish",
                            utterance_id=utterance_id,
                        )
                        wire.append(pack("<h", 2249) * interval, chunk_limit)
                        assert wire.take("nexus.tts.text_ack")["operation_id"] == tts_id
                        _wait_for(
                            lambda: len(previews) == len(tts_calls) == 1,
                            "Both original native requests must be in flight before first output",
                        )
                        first_outputs.set()
                        hypothesis = wire.hypothesis(_FRESH, 0, interval)
                        prefix.release_tail.set()
                        asr_id = hypothesis["operation_id"]
                        assert tts_id != asr_id
                        audio_delta = wire.take("nexus.tts.audio.delta")
                        assert audio_delta["operation_id"] == tts_id
                        assert audio_delta["sample_count"] == len(_CHUNK) // 2
                        assert base64.b64decode(audio_delta["audio"], validate=True) == _CHUNK
                        assert len(previews) == len(tts_calls) == 1 and not reviews
                        for lane in (asr_id, tts_id):
                            operation = _operation(client, lane)
                            assert (operation["status"], operation["cleanup_state"]) == (
                                "running",
                                "pending",
                            )

                        _command(socket, "input_audio_buffer.commit", "commit-duplex")
                        assert (
                            wire.take("input_audio_buffer.committed")["item_id"]
                            == hypothesis["item_id"]
                        )
                        segment = wire.take("nexus.transcription.segment_closed")
                        for key in ("operation_id", "item_id", "segment_id", "sample_span"):
                            assert segment[key] == hypothesis[key]
                        review.release_tail.set()
                        final = wire.take("conversation.item.input_audio_transcription.completed")
                        assert (
                            final["transcript"] == _REVIEWED
                            and final["item_id"] == segment["item_id"]
                        )
                        finish_tts.set()

                        _command(socket, "nexus.session.close", "drain-duplex", mode="drain")
                        with speech_pool(cleanup_dsn.get_secret_value(), schema=schema) as pool:
                            cleanup = RealtimeSessionCleanup(
                                PostgresRealtimeSessions(
                                    pool, PostgresRealtimeSessionPolicy().resolve
                                ),
                                PostgresLeaseTransactions(pool),
                                deployment_id=duplex.setup.deployment_id,
                            )
                            _wait_for(
                                lambda: (
                                    cleanup.run_once(limit=1)
                                    == (CleanupSweep(session["id"], "settled"),)
                                ),
                                "The original duplex leases did not settle",
                            )
                        done = [wire.take("nexus.operation.done") for _ in range(2)]
                        assert {event["operation_id"] for event in done} == {asr_id, tts_id}
                        assert all(
                            event["status"] == "succeeded" and event["cleanup_state"] == "complete"
                            for event in done
                        )
                        assert wire.take("nexus.session.closed")["status"] == "closed"
                        with pytest.raises(ConnectionClosedOK):
                            socket.recv(timeout=5)
                    return session["id"], asr_id, tts_id, ready["stream_epoch"]

            try:
                session_id, asr_id, tts_id, epoch = await asyncio.to_thread(observe_duplex)
            finally:
                first_outputs.set()
                finish_tts.set()
    assert len(previews) == len(reviews) == len(tts_calls) == 1
    leases = db.admin.execute(
        "SELECT lease_state, budget_released_at_us FROM admission_leases"
    ).fetchall()
    assert len(leases) == 3
    assert all(
        row["lease_state"] == "released" and row["budget_released_at_us"] is not None
        for row in leases
    )

    def observation(marker: str) -> dict[str, Any]:
        prefix = f"{marker} "
        records = [
            json.loads(record.getMessage().removeprefix(prefix))
            for record in caplog.records
            if record.getMessage().startswith(prefix)
        ]
        assert len(records) == 1, f"Expected one {marker} observation"
        (record,) = records
        assert isinstance(record, dict)
        return record

    asr_sample = observation("realtime_asr_first_preview")
    tts_sample = observation("realtime_tts_first_pcm")
    ready_sample = observation("realtime_duplex_ready")
    [attempt] = db.admin.execute(
        "SELECT operation_id, attempt_id FROM admission_attempts"
    ).fetchall()
    original = {**attempt, "stream_epoch": epoch}
    assert ready_sample == {
        **original,
        "deployment_id": duplex.setup.deployment_id,
        "session_id": session_id,
        "asr_operation_id": asr_id,
        "tts_operation_id": tts_id,
        "asr_preview_submit_intent_id": asr_sample["submit_intent_id"],
        "tts_submit_intent_id": tts_sample["submit_intent_id"],
    }
    assert asr_sample["session_id"] == session_id
    for sample in (asr_sample, tts_sample):
        assert {key: sample[key] for key in original} == original
        assert sample["outcome"] == "written" and sample["latency_ns"] > 0
    await asyncio.to_thread(
        _verify_first_output_report, tmp_path, caplog.records, ready_sample, asr_sample, tts_sample
    )


def _verify_first_output_report(
    tmp_path: Path,
    captured: list[logging.LogRecord],
    ready: dict[str, Any],
    asr_sample: dict[str, Any],
    tts_sample: dict[str, Any],
) -> None:
    records = [
        record
        for record in captured
        if record.getMessage().startswith(
            ("realtime_duplex_ready ", "realtime_asr_first_preview ", "realtime_tts_first_pcm ")
        )
    ]
    stamps = [datetime.fromtimestamp(record.created, UTC) for record in records]
    start, end = min(stamps) - timedelta(seconds=1), max(stamps) + timedelta(seconds=1)
    started_at = start.isoformat()
    window, api_log, gateway_log = (
        tmp_path / filename for filename in ("window.json", "api.log", "gateway.log")
    )
    window.write_text(
        json.dumps(
            {
                "deployment_id": ready["deployment_id"],
                "window_start": started_at,
                "window_end": end.isoformat(),
                "trials": [
                    {
                        "trial_id": "duplex",
                        "started_at": started_at,
                        "session_id": ready["session_id"],
                    },
                    {
                        "trial_id": "refused",
                        "started_at": started_at,
                        "session_id": None,
                        "failure": "rejected",
                    },
                ],
            }
        )
    )
    timestamped = [
        f"{stamp.isoformat()} INFO: {record.getMessage()}\n"
        for stamp, record in zip(stamps, records, strict=True)
    ]
    api_log.write_text(
        "".join(line for line in timestamped if "realtime_tts_first_pcm " not in line)
    )
    [gateway_line] = [line for line in timestamped if "realtime_tts_first_pcm " in line]
    outside = (start - timedelta(seconds=1)).isoformat()
    gateway_log.write_text(f"{outside} {gateway_line.split(maxsplit=1)[1]}{gateway_line}")
    command = [
        sys.executable,
        str(
            Path(__file__).resolve().parents[2]
            / "scripts/dev-env/summarize-realtime-first-output.py"
        ),
        str(window),
        str(api_log),
        str(gateway_log),
    ]
    report = subprocess.run(command, check=False, capture_output=True, text=True, timeout=5)
    assert report.returncode == 0, report.stderr
    summary = json.loads(report.stdout)
    assert (summary["trial_count"], summary["paired_writes"]) == (2, 1)
    for direction, sample in (("asr", asr_sample), ("tts", tts_sample)):
        assert summary[direction] == {
            "sample_count": 1,
            "p95_ms": sample["latency_ns"] / 1_000_000,
            "failure_rate": 0.5,
            "failures": {"rejected": 1},
        }

    wrong_submit = gateway_line.replace(tts_sample["submit_intent_id"], "wrong-tts-submit")
    assert wrong_submit != gateway_line
    gateway_log.write_text(wrong_submit)
    report = subprocess.run(command, check=False, capture_output=True, text=True, timeout=5)
    assert report.returncode == 1, report.stderr
    summary = json.loads(report.stdout)
    assert summary["paired_writes"] == 0 and summary["asr"]["sample_count"] == 1
    assert summary["tts"] == {
        "sample_count": 0,
        "p95_ms": None,
        "failure_rate": 1.0,
        "failures": {"identity_mismatch": 1, "rejected": 1},
    }

    api_log.write_text("".join(line for line in timestamped if "realtime_duplex_ready " in line))
    gateway_log.write_text(gateway_line)
    report = subprocess.run(command, check=False, capture_output=True, text=True, timeout=5)
    assert report.returncode == 1, report.stderr
    summary = json.loads(report.stdout)
    assert summary["paired_writes"] == 0 and summary["tts"]["sample_count"] == 1
    assert summary["asr"] == {
        "sample_count": 0,
        "p95_ms": None,
        "failure_rate": 1.0,
        "failures": {"missing_sample": 1, "rejected": 1},
    }
