"""Public ASR through isolated PostgreSQL, real TLS and a synthetic native server."""

from __future__ import annotations

import base64
import json
import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socket import socket
from struct import pack
from threading import Event
from typing import Any, Literal, cast

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import AnyHttpUrl, SecretStr
from speechnexus_contracts import parse as parse_public
from speechnexus_contracts.realtime import parse as parse_session
from speechnexus_contracts.realtime_events import parse as parse_event
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from tests.integration import test_realtime_session_admission_pg as admission
from tests.integration import test_realtime_sessions_http_pg as catalogue
from tests.integration.test_gateway_submit_http import TOKEN
from tests.integration.test_realtime_session_admission_pg import (
    AdmissionDatabase,
    ClosurePorts,
)
from tests.integration.test_realtime_session_admission_pg import closure_ports as closure_ports
from tests.integration.test_realtime_session_admission_pg import database as database
from tests.integration.test_realtime_session_admission_pg import (
    realtime_gateway_app_factory as realtime_gateway_app_factory,
)
from tests.integration.test_realtime_session_assembly_pg import _recipe, _settings
from tests.integration.test_realtime_sessions_pg import Database
from tests.support.runtime_controller_tls import TLSFiles, tls_files
from tests.unit.gateway.test_vllm_asr import response_bytes
from websockets.exceptions import ConnectionClosedOK, InvalidStatus
from websockets.sync.client import ClientConnection, connect
from websockets.typing import Origin

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.realtime_session_cleanup import (
    CleanupSweep,
    RealtimeSessionCleanup,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    realtime_session_grants,
)
from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrProcessorFactory
from speechnexus_gateway.application.realtime_asr_segments import RealtimeAsrSegmentDispatch
from speechnexus_gateway.domain.submission import ExecutionState
from speechnexus_gateway.infrastructure.submit_postgres import PostgresSubmissionLedger

pytestmark = pytest.mark.integration

_NATIVE_TOKEN = "ab" * 32
_FINAL = "synthetic reviewed caption"
_DISCARDED = pack("<h", -1092) * 2400
_REVIEWED = pack("<h", 875) * 2400


@pytest.fixture
def admission_database(database: Database, monkeypatch: pytest.MonkeyPatch) -> AdmissionDatabase:
    review = tuple(stage for stage in admission._STAGE_PINS if stage.stage_role == "asr_review")
    monkeypatch.setattr(admission, "_STAGE_PINS", review)
    monkeypatch.setattr(
        admission,
        "_seed_reviewed_catalogue",
        partial(catalogue._seed_reviewed_catalogue, stage_roles=("asr_review",)),
    )
    seed: Callable[[Database], AdmissionDatabase] = cast(
        Any, admission.admission_database
    ).__wrapped__
    return seed(database)


@pytest.fixture
def public_settings(admission_database: AdmissionDatabase, tmp_path: Path) -> Iterator[Settings]:
    test_dsn = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not test_dsn:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    database = admission_database.database
    recipe = tmp_path / "review-recipe.json"
    now = admission_database.now
    _recipe(recipe, now, now + timedelta(minutes=5))
    role = database.role + "_serving"
    principal = sql.Identifier(role)
    password = "synthetic-public-asr-serving-role"
    database.admin.execute(
        sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
            principal, sql.Literal(password)
        )
    )
    try:
        for grant in realtime_session_grants(database.schema, role):
            database.admin.execute(grant)
        yield _settings(database, make_conninfo(test_dsn, user=role, password=password), recipe)
    finally:
        database.admin.execute(sql.SQL("DROP OWNED BY {}").format(principal))
        database.admin.execute(sql.SQL("DROP ROLE {}").format(principal))


@contextmanager
def _serve_tls(make_app: Callable[[str], Starlette], tls: TLSFiles) -> Iterator[str]:
    with socket() as listener, ThreadPoolExecutor(1) as executor:
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(
                make_app(origin),
                ssl_certfile=str(tls.certificate),
                ssl_keyfile=str(tls.key),
                ws="websockets-sansio",
                access_log=False,
                log_level="error",
                timeout_graceful_shutdown=2,
            )
        )
        running = executor.submit(server.run, sockets=[listener])
        try:
            deadline = time.monotonic() + 5
            while not server.started and not running.done() and time.monotonic() < deadline:
                time.sleep(0.01)
            if running.done():
                running.result()
            assert server.started, "The isolated TLS service did not start"
            yield origin
        finally:
            server.should_exit = True
            running.result(timeout=10)


@contextmanager
def _scripted_native(
    db: AdmissionDatabase,
    tmp_path: Path,
    *,
    browser_capture: bool = False,
) -> Iterator[tuple[Path, Event, list[str]]]:
    finish = Event()
    native_requests: list[str] = []

    class Native(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            self.connection.settimeout(5)
            request_id = self.headers["X-Request-ID"]
            assert request_id and self.path == "/v1/audio/transcriptions"
            assert self.headers["Authorization"] == f"Bearer {_NATIVE_TOKEN}"
            self.rfile.read(int(self.headers["Content-Length"]))
            [row] = db.rows("gateway_realtime_asr_segments")
            assert row["native_request_id"] == request_id
            assert (row["segment_seq"], row["start_sample"]) == (0, 0)
            if browser_capture:
                assert row["end_sample"] > 0 and row["native_sample_count"] > 0
            else:
                assert row["end_sample"] == 2400
                assert row["wire_pcm_digest"] == "sha256:" + sha256(_REVIEWED).hexdigest()
            native_requests.append(request_id)
            payload = response_bytes(text=_FINAL).replace(
                b"transcribe-request-1", f"transcribe-{request_id}".encode()
            )
            first, tail = payload.split(b"\n\n", 1)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Request-ID", request_id)
            self.end_headers()
            self.wfile.write(first + b"\n\n")
            self.wfile.flush()
            assert finish.wait(5), "The public connection did not publish the native preview"
            self.wfile.write(tail)

    with HTTPServer(("127.0.0.1", 0), Native) as native, ThreadPoolExecutor(1) as executor:
        binding = admission._RUNTIME_PLAN.binding
        endpoint = tmp_path / "native-endpoint.json"
        endpoint.write_text(
            json.dumps(
                {
                    "protocol": "vllm_api_key_v1",
                    "target": {
                        "host_node_id": binding.target_node_id,
                        "gateway_id": binding.gateway_id,
                        "pool_id": binding.pool_id,
                        "instance_id": admission._RUNTIME_REQUEST.instance_id,
                        "instance_generation": admission._RUNTIME_REQUEST.instance_generation,
                        "binding_revision_id": binding.binding_revision_id,
                    },
                    "address": "127.0.0.1",
                    "port": native.server_port,
                    "served_model": "synthetic-asr",
                    "bearer_token": _NATIVE_TOKEN,
                }
            ),
            encoding="utf-8",
        )
        endpoint.chmod(0o600)
        running = executor.submit(native.serve_forever, poll_interval=0.02)
        try:
            yield endpoint, finish, native_requests
        finally:
            finish.set()
            native.shutdown()
            running.result(timeout=5)


@contextmanager
def _public_client(
    settings: Settings,
    gateway_app: FastAPI,
    tls: TLSFiles,
    *,
    workbench_dist: Path | None = None,
) -> Iterator[httpx.Client]:
    with _serve_tls(lambda _origin: gateway_app, tls) as upstream:
        context = tls.client_context()

        def build_public(origin: str) -> Starlette:
            public = create_app(
                settings=settings.model_copy(
                    update={
                        "asset_allowed_hosts": ("127.0.0.1",),
                        "asset_allowed_origins": (origin,),
                        "execution_gateway_base_url": AnyHttpUrl(upstream),
                        "execution_gateway_component_credential": SecretStr(TOKEN),
                        "realtime_gateway_ca_file": tls.certificate,
                    }
                )
            )
            if workbench_dist is None:
                return public

            async def index(_request: Request) -> FileResponse:
                return FileResponse(workbench_dist / "index.html")

            async def favicon(_request: Request) -> FileResponse:
                return FileResponse(workbench_dist / "favicon.svg")

            # Serve the built UI on the same origin while keeping public ingress intact.
            return Starlette(
                routes=[
                    Route("/", index),
                    Route("/workbench", index),
                    Route("/favicon.svg", favicon),
                    Mount("/assets", app=StaticFiles(directory=workbench_dist / "assets")),
                    Mount("/", app=public),
                ],
                lifespan=public.router.lifespan_context,
            )

        with (
            _serve_tls(build_public, tls) as origin,
            httpx.Client(base_url=origin, verify=context, trust_env=False, timeout=5) as client,
        ):
            yield client


def _native_gateway(
    factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    endpoint: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    with monkeypatch.context() as env:
        env.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
        env.setenv("SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE", str(endpoint))
        return factory(None)


def _create(client: httpx.Client) -> tuple[str, dict[str, Any]]:
    response = client.post(
        catalogue._PATH,
        headers={"Idempotency-Key": "public-asr-test-create"},
        json={
            "profile": catalogue._PROFILE,
            "modalities": ["asr"],
            "models": {"asr": catalogue._BINDING},
        },
    )
    assert response.status_code == 201, response.text
    session = dict(parse_session("RealtimeSession", response.json()))
    assert session["status"] == "created" and session["cleanup_state"] == "not_required"
    assert session["connection_url"] == f"/v1/realtime?session_id={session['id']}"
    origin = str(client.base_url).rstrip("/")
    return origin.replace("https://", "wss://", 1) + session["connection_url"], session


def _command(socket: ClientConnection, kind: str, event_id: str, **fields: Any) -> None:
    event = {"type": kind, "event_id": event_id, **fields}
    parse_event("RealtimeEvent", event)
    socket.send(json.dumps(event))


def _event(socket: ClientConnection, kind: str) -> dict[str, Any]:
    wire = socket.recv(timeout=5)
    assert isinstance(wire, str), "Public realtime only delivers JSON text"
    event = dict(parse_event("RealtimeEvent", json.loads(wire)))
    assert event["type"] == kind, event
    return event


@contextmanager
def _pause_after_native_terminal(
    monkeypatch: pytest.MonkeyPatch, *, enabled: bool
) -> Iterator[tuple[Event, Event]]:
    recorded, publish = Event(), Event()
    if not enabled:
        yield recorded, publish
        return
    record = PostgresSubmissionLedger.record_realtime_asr_segment_terminal

    def record_and_pause(
        ledger: PostgresSubmissionLedger,
        dispatch: RealtimeAsrSegmentDispatch,
        **fields: Any,
    ) -> None:
        record(ledger, dispatch, **fields)
        recorded.set()
        assert publish.wait(10), "The test did not unblock final publication"

    with monkeypatch.context() as patch:
        patch.setattr(
            PostgresSubmissionLedger, "record_realtime_asr_segment_terminal", record_and_pause
        )
        try:
            yield recorded, publish
        finally:
            publish.set()


def _release_closed_session(
    db: AdmissionDatabase,
    closure_ports: ClosurePorts,
    *,
    session_id: str,
    submit_intent_id: str,
    expected: ExecutionState,
) -> None:
    deadline = time.monotonic() + 5
    while not (evidence := db.rows("execution_stop_evidence")) and time.monotonic() < deadline:
        time.sleep(0.02)
    [stop] = evidence
    assert stop["submit_intent_id"] == submit_intent_id
    [terminal] = db.rows("submit_intents")
    assert terminal["submit_intent_id"] == submit_intent_id
    assert terminal["execution_state"] == expected.value
    cleanup = RealtimeSessionCleanup(
        db.store(database_clock=True), closure_ports.leases, deployment_id=admission._DEPLOYMENT
    )
    assert cleanup.run_once(limit=1) == (CleanupSweep(session_id, "settled"),)


@pytest.mark.parametrize(
    ("mode", "close_timing", "close_route"),
    [
        pytest.param("drain", "native-pending", "rest", id="drain"),
        pytest.param("drain", "native-pending", "socket", id="drain-in-band"),
        pytest.param("drain", "before-publication", "rest", id="drain-reaped-before-final"),
        pytest.param("abort", "before-publication", "rest", id="abort-suppresses-final"),
        pytest.param("abort", "after-publication", "rest", id="abort"),
        pytest.param("drain", "after-publication", "lost-transport", id="lost-transport"),
    ],
)
def test_public_review_waits_for_commit_and_reconciles_durable_close(
    admission_database: AdmissionDatabase,
    public_settings: Settings,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: Literal["drain", "abort"],
    close_timing: Literal["native-pending", "before-publication", "after-publication"],
    close_route: Literal["rest", "socket", "lost-transport"],
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    tls = tls_files(tmp_path / "public-asr-pki")
    with (
        _scripted_native(db, tmp_path) as (endpoint, finish, native_requests),
        _public_client(
            public_settings,
            _native_gateway(realtime_gateway_app_factory, endpoint, monkeypatch),
            tls,
        ) as client,
        _pause_after_native_terminal(monkeypatch, enabled=close_timing == "before-publication") as (
            recorded,
            publish,
        ),
    ):
        url, session = _create(client)
        assert store.get(admission._DEPLOYMENT, session["id"]).plan.command["stage_roles"] == [
            "asr_review"
        ]
        assert db.rows("speech_realtime_session_connections") == []
        assert db.rows("admission_leases") == []
        with pytest.raises(InvalidStatus) as denied_origin:
            connect(
                url,
                origin=Origin("https://untrusted.invalid"),
                ssl=tls.client_context(),
                proxy=None,
            )
        assert denied_origin.value.response.status_code == 403
        assert db.rows("speech_realtime_session_connections") == []
        origin = Origin(str(client.base_url).rstrip("/"))
        with connect(url, origin=origin, ssl=tls.client_context(), proxy=None) as public:
            created = _event(public, "session.created")
            ready = _event(public, "nexus.session.ready")
            [pin] = db.rows("speech_realtime_session_connections")
            [submit] = db.rows("submit_intents")
            [claim] = db.rows("gateway_realtime_stream_claims")
            assert claim["submit_intent_id"] == submit["submit_intent_id"]
            assert created["session"]["id"] == ready["session_id"] == session["id"]
            assert ready["stream_epoch"] == pin["stream_epoch"]
            assert (
                ready["effective_configuration"]["models"]
                == session["effective_configuration"]["models"]
            )
            assert ready["input_credit_samples"] > 0

            _command(
                public,
                "input_audio_buffer.append",
                "append-discarded",
                audio=base64.b64encode(_DISCARDED).decode("ascii"),
            )
            assert _event(public, "nexus.input.ack")["accepted_through_sample"] == 2400
            _command(public, "input_audio_buffer.clear", "clear-discarded")
            _event(public, "input_audio_buffer.cleared")
            assert _event(public, "nexus.input.ack")["accepted_through_sample"] == 2400
            _command(
                public,
                "input_audio_buffer.append",
                "append-reviewed",
                audio=base64.b64encode(_REVIEWED).decode("ascii"),
            )
            assert _event(public, "nexus.input.ack")["accepted_through_sample"] == 4800
            assert not native_requests and db.rows("gateway_realtime_asr_segments") == []

            _command(public, "input_audio_buffer.commit", "commit-reviewed")
            committed = _event(public, "input_audio_buffer.committed")
            segment = _event(public, "nexus.transcription.segment_closed")
            assert _event(public, "nexus.input.ack")["accepted_through_sample"] == 4800
            preview = _event(public, "nexus.transcription.hypothesis")
            assert segment["operation_id"] == preview["operation_id"] == pin["operation_id"]
            assert segment["segment_id"] == preview["segment_id"]
            assert segment["item_id"] == committed["item_id"]
            assert segment["sample_span"] == preview["sample_span"] == {"start": 2400, "end": 4800}
            assert preview["text"] == _FINAL
            assert (
                len(native_requests) == 1
                and db.rows("gateway_realtime_asr_segment_terminals") == []
            )
            path = f"{catalogue._PATH}/{session['id']}"
            operation_path = f"/v1/nexus/operations/{pin['operation_id']}"
            operation = client.get(operation_path)
            assert operation.status_code == 200, operation.text
            running = parse_public("Operation", operation.json())
            assert (running["session_id"], running["status"], running["cleanup_state"]) == (
                session["id"],
                "running",
                "pending",
            )
            assert client.get(path).json()["status"] == "active"
            if close_timing == "after-publication":
                finish.set()
                completed = _event(public, "conversation.item.input_audio_transcription.completed")
                assert (
                    completed["item_id"] == committed["item_id"]
                    and completed["transcript"] == _FINAL
                )
                assert len(db.rows("gateway_realtime_asr_segment_terminals")) == 1
                assert db.rows("execution_stop_evidence") == []

            _command(public, "input_audio_buffer.commit", "commit-reviewed")
            assert _event(public, "input_audio_buffer.committed")["item_id"] == committed["item_id"]
            replayed = _event(public, "nexus.transcription.segment_closed")
            assert (replayed["operation_id"], replayed["segment_id"], replayed["sample_span"]) == (
                segment["operation_id"],
                segment["segment_id"],
                segment["sample_span"],
            )
            assert _event(public, "nexus.input.ack")["accepted_through_sample"] == 4800
            _command(
                public,
                "input_audio_buffer.append",
                "append-reviewed",
                audio=base64.b64encode(_DISCARDED).decode("ascii"),
            )
            assert _event(public, "error")["error"]["code"] == "idempotency_conflict"
            assert len(native_requests) == 1 and len(db.rows("gateway_realtime_asr_segments")) == 1
            if close_timing != "after-publication":
                _command(
                    public,
                    "input_audio_buffer.append",
                    "append-second",
                    audio=base64.b64encode(_REVIEWED).decode("ascii"),
                )
                assert _event(public, "nexus.input.ack")["accepted_through_sample"] == 7200
            if close_timing == "before-publication":
                finish.set()
                assert recorded.wait(5), "The Gateway did not record the native terminal"

            close_event_id = None
            if close_route == "socket":
                close_event_id = "close-live-session"
                _command(public, "nexus.session.close", close_event_id, mode=mode)
                deadline = time.monotonic() + 5
                while True:
                    response = client.get(path)
                    assert response.status_code == 200, response.text
                    draining = parse_session("RealtimeSession", response.json())
                    if draining["status"] == "draining" or time.monotonic() >= deadline:
                        break
                    time.sleep(0.02)
            else:
                response = client.post(
                    f"{path}/cancellations",
                    headers={"Idempotency-Key": "public-asr-test-close"},
                    json={"mode": mode},
                )
                assert response.status_code == 202, response.text
                draining = parse_session("RealtimeSession", response.json())
            assert draining["status"] == "draining" and draining["cleanup_state"] == "pending"
            assert draining["terminal_operations"] == []
            with pytest.raises(TimeoutError):
                public.recv(timeout=1.25)
            pending = parse_public("Operation", client.get(operation_path).json())
            assert pending["status"] == "running" and pending["cleanup_state"] == "pending"
            assert pending.get("receipt") is None
            [still_held] = db.rows("admission_leases")
            assert still_held["budget_released_at_us"] is None
            if close_route == "lost-transport":
                public.close()
            if close_timing != "after-publication":
                _command(public, "input_audio_buffer.commit", "commit-second")
            if close_timing == "native-pending":
                assert not finish.is_set()
                assert db.rows("gateway_realtime_asr_segment_terminals") == []
                assert db.rows("execution_stop_evidence") == []
                finish.set()
            gateway_state = ExecutionState.SUCCEEDED if mode == "drain" else ExecutionState.ABORTED
            settle = partial(
                _release_closed_session,
                db,
                closure_ports,
                session_id=session["id"],
                submit_intent_id=submit["submit_intent_id"],
                expected=gateway_state,
            )
            if close_timing == "before-publication":
                try:
                    settle()
                    [released] = db.rows("admission_leases")
                    assert released["budget_released_at_us"] is not None
                    settled = parse_public("Operation", client.get(operation_path).json())
                    assert settled["cleanup_state"] == "complete"
                    assert settled["status"] == ("succeeded" if mode == "drain" else "cancelled")
                finally:
                    publish.set()
            if mode == "drain" and close_timing != "after-publication":
                completed = _event(public, "conversation.item.input_audio_transcription.completed")
                assert completed["item_id"] == segment["item_id"]
                assert completed["transcript"] == _FINAL
                [dispatch] = db.rows("gateway_realtime_asr_segments")
                [native_terminal] = db.rows("gateway_realtime_asr_segment_terminals")
                assert (
                    (dispatch["submit_intent_id"], dispatch["segment_seq"])
                    == (
                        native_terminal["submit_intent_id"],
                        native_terminal["segment_seq"],
                    )
                    == (submit["submit_intent_id"], 0)
                )

            if close_timing != "before-publication":
                settle()
            expected = "succeeded" if mode == "drain" else "cancelled"
            done = wire_reference = None
            if close_route != "lost-transport":
                done = _event(public, "nexus.operation.done")
                closed_event = _event(public, "nexus.session.closed")
                assert done["seq"] < closed_event["seq"]
                assert (
                    done.get("client_event_id")
                    == closed_event.get("client_event_id")
                    == (close_event_id)
                )
                assert (done["operation_id"], done["status"], done["cleanup_state"]) == (
                    pin["operation_id"],
                    expected,
                    "complete",
                )
                if mode == "drain" and close_timing != "after-publication":
                    assert segment["seq"] < preview["seq"] < done["seq"]
                    assert done["operation_id"] == segment["operation_id"]
                [wire_reference] = closed_event["operations"]
                with pytest.raises(ConnectionClosedOK) as closed_socket:
                    public.recv(timeout=5)
                assert (
                    closed_socket.value.rcvd is not None and closed_socket.value.rcvd.code == 1000
                )

            response = client.get(path)
            assert response.status_code == 200, response.text
            closed = parse_session("RealtimeSession", response.json())
            assert closed["status"] == "closed" and closed["cleanup_state"] == "complete"
            assert closed["connection_url"] is None and closed["closed_at"] is not None
            [reference] = closed["terminal_operations"]
            if wire_reference is not None:
                assert reference == {**wire_reference, "cleanup_state": "complete"}
            assert (reference["operation_id"], reference["status"]) == (
                pin["operation_id"],
                expected,
            )
            final_reply = client.get(operation_path)
            assert final_reply.status_code == 200, final_reply.text
            final = parse_public("Operation", final_reply.json())
            assert final["session_id"] == session["id"] and final["status"] == expected
            assert final["cleanup_state"] == "complete"
            if done is not None:
                assert done.get("receipt") == final.get("receipt")
            if mode == "drain":
                receipt = final["receipt"]
                assert receipt is not None and receipt["receipt_id"] == reference["receipt_id"]
                assert (
                    receipt["effective"]["model_binding"]
                    == ready["effective_configuration"]["models"]["asr"]
                )
            else:
                assert final.get("receipt") is None and reference.get("receipt_id") is None
            assert client.get(operation_path).json() == final
            assert client.get("/v1/nexus/operations/operation-missing").status_code == 404
            if close_route != "socket":
                replay = client.post(
                    f"{path}/cancellations",
                    headers={"Idempotency-Key": "public-asr-test-close"},
                    json={"mode": mode},
                )
                assert replay.status_code == 202 and replay.json() == draining
            for _ in range(2):
                settled_cancel = client.post(
                    f"{path}/cancellations",
                    headers={"Idempotency-Key": "public-asr-test-settled"},
                    json={"mode": mode},
                )
                assert settled_cancel.status_code == 200 and settled_cancel.json() == closed
            assert len(db.rows("execution_stop_evidence")) == 1
            [lease] = db.rows("admission_leases")
            assert lease["budget_released_at_us"] is not None
            assert len(native_requests) == 1 and len(db.rows("gateway_realtime_asr_segments")) == 1


def test_public_session_cannot_be_ready_without_a_gateway_processor(
    admission_database: AdmissionDatabase,
    public_settings: Settings,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    tmp_path: Path,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    tls = tls_files(tmp_path / "unready-asr-pki")
    with _public_client(public_settings, realtime_gateway_app_factory(None), tls) as client:
        url, session = _create(client)
        assert store.get(admission._DEPLOYMENT, session["id"]).plan.command["stage_roles"] == [
            "asr_review"
        ]
        with pytest.raises(InvalidStatus) as refused:
            connect(url, ssl=tls.client_context(), proxy=None)
        assert refused.value.response.status_code == 503
        error = json.loads(refused.value.response.body)
        assert error["error"]["code"] == "realtime_session_unavailable"
        read = client.get(f"{catalogue._PATH}/{session['id']}")
        assert read.status_code == 200, read.text
        actual = parse_session("RealtimeSession", read.json())
        assert actual["status"] == "draining" and actual["cleanup_state"] == "pending"
        assert actual["terminal_operations"] == []
        [pin] = db.rows("speech_realtime_session_connections")
        operation = client.get(f"/v1/nexus/operations/{pin['operation_id']}")
        assert operation.status_code == 200, operation.text
        pending = parse_public("Operation", operation.json())
        assert pending["status"] == "accepted" and pending.get("receipt") is None
        assert db.rows("gateway_realtime_stream_claims") == []
        assert db.rows("gateway_realtime_asr_segments") == []

        [submit] = db.rows("submit_intents")
        placement = admission._RUNTIME_PLAN.binding
        terminal = closure_ports.gateway.finalize_realtime_asr(
            submit["submit_intent_id"],
            gateway_id=placement.gateway_id,
            host_node_id=placement.target_node_id,
        )
        assert terminal is not None and terminal.execution_state is ExecutionState.FAILED
        assert store.reconcile_closure(
            admission._DEPLOYMENT, session["id"], closure_ports.leases
        ).cleanup_complete
        operation = client.get(f"/v1/nexus/operations/{pin['operation_id']}")
        assert operation.status_code == 200, operation.text
        failed = parse_public("Operation", operation.json())
        assert failed["status"] == "failed" and failed["cleanup_state"] == "complete"
        failure = failed.get("error")
        assert failure is not None and failure["code"] == "stream_disconnected"
        assert failed.get("receipt") is None
        path = f"{catalogue._PATH}/{session['id']}"
        response = client.get(path)
        assert response.status_code == 200, response.text
        closed = parse_session("RealtimeSession", response.json())
        assert closed["status"] == "failed" and closed["error"] == failure
        [reference] = closed["terminal_operations"]
        assert reference["operation_id"] == pin["operation_id"] and reference["status"] == "failed"
        assert db.rows("execution_stop_evidence") == []  # The known no-dispatch path releases.
        [lease] = db.rows("admission_leases")
        assert lease["budget_released_at_us"] is not None
        for _ in range(2):
            response = client.post(
                f"{path}/cancellations",
                headers={"Idempotency-Key": "public-asr-test-failed"},
                json={"mode": "abort"},
            )
            assert response.status_code == 200 and response.json() == closed
