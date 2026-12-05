"""Drive the production private ASR preview transport against PostgreSQL and native SSE."""

import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from struct import pack
from threading import Event, Lock
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from speechnexus_contracts.execution_stream import parse
from tests.integration.test_realtime_public_stream_pg import _release_closed_session, _serve_tls
from tests.integration.test_realtime_session_admission_pg import (
    _CONNECTION,
    _DEPLOYMENT,
    _GATEWAY_HEADERS,
    _REALTIME_PREPARE_PATH,
    _REALTIME_STREAM_PATH,
    _WORKSPACE,
    AdmissionDatabase,
    ClosurePorts,
    _realtime_prepare_requests,
    _snx1_input,
    _stream_open_event,
)
from tests.integration.test_realtime_session_admission_pg import (
    admission_database as admission_database,
)
from tests.integration.test_realtime_session_admission_pg import closure_ports as closure_ports
from tests.integration.test_realtime_session_admission_pg import database as database
from tests.integration.test_realtime_session_admission_pg import (
    realtime_gateway_app_factory as realtime_gateway_app_factory,
)
from tests.integration.test_realtime_sessions_http_pg import _BINDING, _PROFILE
from tests.integration.test_realtime_tts_gateway_ws_pg import _write_private
from tests.support.runtime_controller_tls import tls_files
from tests.unit.gateway.test_vllm_asr import event as native_event
from tests.unit.gateway.test_vllm_asr import response_bytes
from websockets.exceptions import ConnectionClosedOK
from websockets.sync.client import ClientConnection, connect

from speechnexus_backend.speech.domain.public_jobs import canonical_digest
from speechnexus_backend.speech.domain.realtime_sessions import SessionCreateIntent
from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrProcessorFactory
from speechnexus_gateway.domain.submission import ExecutionState, SubmissionIdentity
from speechnexus_gateway.interfaces.execution_payloads import submit_request_from_payload

pytestmark = pytest.mark.integration

_SEGMENTS = "gateway_realtime_asr_segments"
_TERMINALS = "gateway_realtime_asr_segment_terminals"
_TOKEN = "b1" * 32
_PREVIEWS = ("first synthetic prefix", "expanded synthetic prefix", "fresh synthetic segment")


@contextmanager
def _native_asr(
    db: AdmissionDatabase, response_gates: tuple[Event, ...]
) -> Iterator[tuple[int, list[str]]]:
    requests: list[str] = []
    failures: list[Exception] = []
    request_lock = Lock()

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
                with request_lock:
                    index = len(requests)
                    requests.append(request_id)
                    assert len(db.rows(_TERMINALS)) == index, (
                        "A native request overlapped its predecessor"
                    )
                    assert db.rows(_SEGMENTS)[index]["native_request_id"] == request_id

                payload = response_bytes(text=_PREVIEWS[index])
                first, tail = payload.split(b"\n\n", 1)
                first += b"\n\n"
                if index == 1:
                    tail = native_event([{"delta": {"content": " late discarded suffix"}}]) + tail
                response_id = f"transcribe-{request_id}".encode()
                first = first.replace(b"transcribe-request-1", response_id)
                tail = tail.replace(b"transcribe-request-1", response_id)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(first) + len(tail)))
                self.send_header("X-Request-ID", request_id)
                self.end_headers()
                self.wfile.write(first)
                self.wfile.flush()
                if index < len(response_gates):
                    assert response_gates[index].wait(5), "The test did not release the SSE tail"
                self.wfile.write(tail)
            except Exception as error:
                failures.append(error)

    with ThreadingHTTPServer(("127.0.0.1", 0), Native) as server, ThreadPoolExecutor(1) as executor:
        server.daemon_threads = False
        serving = executor.submit(server.serve_forever, poll_interval=0.02)
        try:
            yield server.server_port, requests
        finally:
            for gate in response_gates:
                gate.set()
            server.shutdown()
            serving.result(timeout=5)
    assert not failures, failures


def _endpoint(path: Path, identity: SubmissionIdentity, port: int) -> Path:
    return _write_private(
        path,
        {
            "protocol": "vllm_api_key_v1",
            "target": {
                name: getattr(identity, name)
                for name in (
                    "host_node_id",
                    "gateway_id",
                    "pool_id",
                    "instance_id",
                    "instance_generation",
                    "binding_revision_id",
                )
            },
            "address": "127.0.0.1",
            "port": port,
            "served_model": "synthetic-asr",
            "bearer_token": _TOKEN,
        },
    )


def _receive(socket: ClientConnection, expected: str) -> dict[str, Any]:
    wire = socket.recv(timeout=5)
    assert isinstance(wire, str)
    event = dict(parse("ExecutionStreamControlEvent", json.loads(wire)))
    assert event["type"] == expected, event
    return event


@pytest.mark.parametrize("with_review", [False, True], ids=["preview-only", "preview-and-review"])
def test_preview_stream_reset_discards_late_hypothesis_without_losing_native_terminal(
    admission_database: AdmissionDatabase,
    closure_ports: ClosurePorts,
    realtime_gateway_app_factory: Callable[[RealtimeAsrProcessorFactory | None], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    with_review: bool,
) -> None:
    db = admission_database
    store = db.store(database_clock=True)
    request = {
        "profile": _PROFILE,
        "modalities": ["asr"],
        "models": {"asr": _BINDING},
        "overrides": {"asr": {"max_segment_ms": 2000}},
    }
    session = store.create(
        SessionCreateIntent(_DEPLOYMENT, _WORKSPACE, None, canonical_digest(request), 30, request)
    )
    receipt = store.reserve_connection(_DEPLOYMENT, session.session_id, _CONNECTION)
    preview, review = _realtime_prepare_requests(store, session)
    identity = submit_request_from_payload(preview, output_stream_id=None).identity
    opening = _stream_open_event(identity, receipt)
    envelope = {
        key: opening[key]
        for key in ("schema_version", "stream_id", "stream_epoch", "operation_id", "sent_at")
    }
    sample_rate = opening["input"]["sample_rate_hz"]
    limits = session.plan.limits
    command = preview["command"]
    assert command["kind"] == "asr" and command["task_kind"] == "asr_realtime"
    interval = sample_rate * command["parameters"]["preview_interval_ms"] // 1000
    chunk_samples = sample_rate * limits["max_input_chunk_ms"] // 1000
    first, extension, fresh = (pack("<h", level) * interval for level in (875, -1092, 1630))
    discarded = pack("<h", -235) * chunk_samples
    first_terminal, late_terminal = Event(), Event()
    tls = tls_files(tmp_path / "preview-pki")

    with _native_asr(db, (first_terminal, late_terminal)) as (port, native_requests):
        endpoint = _endpoint(tmp_path / "preview-endpoint.json", identity, port)
        monkeypatch.chdir(tmp_path)
        review_key = "SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE"
        if with_review:
            review_identity = submit_request_from_payload(review, output_stream_id=None).identity
            review_endpoint = _endpoint(tmp_path / "review-endpoint.json", review_identity, port)
            monkeypatch.setenv(review_key, str(review_endpoint))
        else:
            monkeypatch.delenv(review_key, raising=False)
        monkeypatch.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "127.0.0.1")
        monkeypatch.setenv("SPEECHNEXUS_GATEWAY_REALTIME_ASR_PREVIEW_ENDPOINT_FILE", str(endpoint))
        app = realtime_gateway_app_factory(None)
        with (
            _serve_tls(lambda _origin: app, tls) as origin,
            httpx.Client(base_url=origin, verify=tls.client_context(), trust_env=False) as http,
        ):
            prepared = http.post(_REALTIME_PREPARE_PATH, headers=_GATEWAY_HEADERS, json=preview)
            assert prepared.status_code == 200, prepared.text
            url = origin.replace("https://", "wss://", 1) + _REALTIME_STREAM_PATH
            with connect(
                url, ssl=tls.client_context(), additional_headers=_GATEWAY_HEADERS, proxy=None
            ) as stream:
                stream.send(json.dumps(opening))
                opened = _receive(stream, "stream.opened")
                assert opened["submit_intent_id"] == identity.submit_intent_id
                accepted = chunk_seq = 0
                credit = opened["input_credit_samples"]

                def ack() -> None:
                    nonlocal credit
                    event = _receive(stream, "stream.input.ack")
                    assert event["accepted_through_sample"] == accepted
                    assert event["credit_samples"] >= max(accepted, credit)
                    credit = event["credit_samples"]

                def send_pcm(pcm: bytes) -> None:
                    nonlocal accepted, chunk_seq
                    for offset in range(0, len(pcm), 2 * chunk_samples):
                        chunk = pcm[offset : offset + 2 * chunk_samples]
                        stream.send(_snx1_input(receipt.stream_epoch, chunk_seq, accepted, chunk))
                        accepted += len(chunk) // 2
                        chunk_seq += 1
                        ack()

                def reset(seq: int, segment_seq: int, through_sample: int) -> None:
                    stream.send(
                        json.dumps(
                            {
                                **envelope,
                                "type": "stream.asr.preview.reset",
                                "attempt_id": identity.attempt_id,
                                "seq": seq,
                                "segment_seq": segment_seq,
                                "through_sample": through_sample,
                            }
                        )
                    )

                send_pcm(first)
                hypothesis = _receive(stream, "stream.asr.preview")
                assert hypothesis["segment_seq"] == 0 and hypothesis["revision"] == 1
                assert hypothesis["sample_span"] == {"start": 0, "end": interval}
                assert hypothesis["text"] == _PREVIEWS[0]
                send_pcm(extension)
                assert len(native_requests) == 1 and db.rows(_TERMINALS) == []
                first_terminal.set()

                expanded = _receive(stream, "stream.asr.preview")
                assert (
                    expanded["segment_seq"] == 0 and expanded["revision"] > hypothesis["revision"]
                )
                assert expanded["sample_span"] == {"start": 0, "end": 2 * interval}
                assert expanded["text"] == _PREVIEWS[1]
                send_pcm(discarded)
                reset(1, 0, accepted - 1)
                assert _receive(stream, "stream.error")["error"]["code"] == "sample_mismatch"
                before_reset = credit
                reset(2, 0, accepted)
                ack()
                assert credit > before_reset
                reset(3, 1, accepted)
                ack()

                fresh_start = accepted
                send_pcm(fresh)
                assert len(native_requests) == 2 and len(db.rows(_TERMINALS)) == 1
                late_terminal.set()
                next_preview = _receive(stream, "stream.asr.preview")
                assert next_preview["segment_seq"] == 2 and next_preview["revision"] == 1
                assert next_preview["sample_span"] == {"start": fresh_start, "end": accepted}
                assert next_preview["text"] == _PREVIEWS[2]
                closing = store.cancel(_DEPLOYMENT, session.session_id, "drain", None)
                assert closing.status == "draining"
                stream.send(
                    json.dumps(
                        {
                            **envelope,
                            "type": "stream.close",
                            "seq": 4,
                            "mode": "drain",
                            "reason": "client_close",
                        }
                    )
                )
                with pytest.raises(ConnectionClosedOK):
                    stream.recv(timeout=5)
            _release_closed_session(
                db,
                closure_ports,
                session_id=session.session_id,
                submit_intent_id=identity.submit_intent_id,
                expected=ExecutionState.SUCCEEDED,
            )

    assert len(set(native_requests)) == len(native_requests) == 3
    assert [(row["start_sample"], row["end_sample"]) for row in db.rows(_SEGMENTS)] == [
        (0, interval),
        (0, 2 * interval),
        (fresh_start, accepted),
    ]
    assert [row["wire_pcm_digest"] for row in db.rows(_SEGMENTS)] == [
        "sha256:" + sha256(pcm).hexdigest() for pcm in (first, first + extension, fresh)
    ]
    assert [(row["submit_intent_id"], row["engine_request_id"]) for row in db.rows(_TERMINALS)] == [
        (identity.submit_intent_id, f"transcribe-{request_id}") for request_id in native_requests
    ]
