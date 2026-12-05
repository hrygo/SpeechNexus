"""Drive the production private WSS route with PostgreSQL and a scripted TCP engine."""

import asyncio
import json
import logging
import struct
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import Any

import psycopg
import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from speechnexus_contracts.execution_stream import parse
from starlette.types import Message, Receive, Scope, Send
from tests.integration.test_gateway_stop_evidence import counters
from tests.integration.test_realtime_tts_stream_pg import (
    _CHUNK,
    _CONNECTION,
    _CREDIT,
    _POLICY,
    _SAMPLE_CAP,
    _SAMPLE_RATE,
    _TOKEN,
    _VOICE,
    NativeRequest,
    _intervals,
    _native,
    _seed_admission,
    _sse_response,
)
from tests.support.execution_reader_database import ReaderFoundation
from tests.support.execution_reader_database import reader_foundation as reader_foundation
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
from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    REALTIME_TTS_TEXT_EVENTS,
    gateway_realtime_tts_text_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    gateway_realtime_tts_unit_grants,
)
from speechnexus_gateway.app import create_app
from speechnexus_gateway.domain.submission import SubmitRequest
from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget
from speechnexus_gateway.interfaces.http import realtime_tts_stream
from speechnexus_gateway.settings import Settings

pytestmark = pytest.mark.integration

_HEADERS = {"Authorization": "Bearer synthetic-gateway-wss"}
_STREAM_PATH = "/internal/v1/executions/realtime/stream"
_WSS_URL = f"wss://testserver{_STREAM_PATH}"
_PREPARE_PATH = "/internal/v1/executions/realtime/prepare"
_EVIDENCE_PATH = "/internal/v1/tts-configuration-evidence"
_TEXT = "合成😀文本"


def _write_private(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o600)
    return path


def _configured_gateway(
    reader: ReaderFoundation, request: SubmitRequest, port: int, directory: Path
) -> FastAPI:
    foundation = reader.foundation
    db = foundation.database
    identity = request.identity
    writer = foundation.gateway_role
    for grant in (
        *gateway_binding_barrier_grants(db.schema, writer),
        *gateway_abort_grants(db.schema, writer),
        *gateway_realtime_fence_grants(db.schema, writer),
        *gateway_realtime_stream_claim_grants(db.schema, writer),
        *realtime_tts_profile_grants(db.schema, writer),
        *gateway_realtime_tts_unit_grants(db.schema, writer),
        *gateway_realtime_tts_text_grants(db.schema, writer),
    ):
        db.query(grant)
    target = RealtimeTtsExecutionTarget(
        identity.host_node_id,
        identity.gateway_id,
        identity.pool_id,
        identity.instance_id,
        identity.instance_generation,
        identity.binding_revision_id,
    )
    endpoint = _write_private(
        directory / "tts-endpoint.json",
        {
            "protocol": "vllm_api_key_v1",
            "target": asdict(target),
            "address": "127.0.0.1",
            "port": port,
            "served_model": "synthetic-tts",
            "bearer_token": _TOKEN,
        },
    )
    deployment = _write_private(
        directory / "tts-config.json",
        {
            "protocol": "realtime_tts_v1",
            "controlled_endpoint_file": str(endpoint),
            "tts_policy": asdict(_POLICY),
            "builtin_voice_binding": asdict(_VOICE),
        },
    )
    return create_app(
        settings=Settings(
            control_database_url=SecretStr(
                make_conninfo(db.url, user=writer, password="synthetic_foundation_test")
            ),
            control_query_database_url=reader.query_database_url,
            control_schema=db.schema,
            node_id=identity.host_node_id,
            gateway_id=identity.gateway_id,
            component_token=SecretStr(_HEADERS["Authorization"].removeprefix("Bearer ")),
            ingress_lock_directory=directory,
            realtime_tts_config_file=deployment,
        ),
    )


@pytest.mark.parametrize("completion", ["finish", "early-drain", "disconnect-before-first-pcm"])
async def test_realtime_tts_gateway_text_route(
    reader_foundation: ReaderFoundation,
    tmp_path: Path,
    completion: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    foundation = reader_foundation.foundation
    db = foundation.database
    request = _seed_admission(foundation)
    counts = counters(foundation)
    observed_before_first_write: list[dict[str, Any]] = []
    clock_ns = 0
    monkeypatch.setattr(realtime_tts_stream, "monotonic_ns", lambda: clock_ns)
    logger = logging.getLogger("uvicorn.error.speechnexus.realtime_tts")
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)

    def first_pcm_observations() -> list[dict[str, Any]]:
        prefix = "realtime_tts_first_pcm "
        return [
            json.loads(record.getMessage().removeprefix(prefix))
            for record in caplog.records
            if record.name == logger.name and record.getMessage().startswith(prefix)
        ]

    async def respond(writer: asyncio.StreamWriter, incoming: NativeRequest) -> None:
        assert incoming.body["input"] == _TEXT
        receipts = db.query(f"SELECT * FROM {REALTIME_TTS_TEXT_EVENTS} ORDER BY text_seq")
        assert [row["text_seq"] for row in receipts] == [0, 1, 2, 3]
        assert receipts[-1]["finished"] == 1
        assert receipts[-1]["committed_codepoints"] == len(_TEXT)
        writer.write(_sse_response(incoming) + _speech_pcm(_CHUNK) + SPEECH_DONE)
        await writer.drain()

    def run_client(app: FastAPI) -> None:
        nonlocal clock_ns
        identity = request.identity
        control_seq = 0
        first_write_attempted = Event()
        disconnected = Event()

        async def transport(scope: Scope, receive: Receive, send: Send) -> None:
            async def checked_send(message: Message) -> None:
                nonlocal clock_ns
                if message["type"] == "websocket.send":
                    text = message.get("text")
                    if text is not None and json.loads(text).get("finished") is True:
                        clock_ns = 200
                    if message.get("bytes") is not None and not first_write_attempted.is_set():
                        observed_before_first_write.extend(first_pcm_observations())
                        first_write_attempted.set()
                        if completion == "disconnect-before-first-pcm":
                            await asyncio.Future[None]()
                        await send(message)
                        clock_ns = 300
                        return
                await send(message)

            try:
                await app(scope, receive, checked_send)
            finally:
                if scope["type"] == "websocket" and first_write_attempted.is_set():
                    disconnected.set()

        def event(kind: str, **payload: Any) -> object:
            nonlocal control_seq
            frame = parse(
                "ExecutionStreamControlEvent",
                {
                    "schema_version": "1.1.0",
                    "type": kind,
                    "stream_id": _CONNECTION,
                    "stream_epoch": 1,
                    "seq": control_seq,
                    "sent_at": datetime.now(UTC).isoformat(),
                    "operation_id": identity.operation_id,
                    **payload,
                },
            )
            control_seq += 1
            return frame

        with TestClient(transport) as http:
            assert http.get(_EVIDENCE_PATH, headers=_HEADERS).status_code == 503
            selection = f"{_EVIDENCE_PATH}?pool_id=tts-realtime"
            assert http.get(selection).status_code == 401
            evidence = http.get(selection, headers=_HEADERS)
            assert evidence.status_code == 200, evidence.text
            assert evidence.json() == {
                "gateway_policy_digest": _POLICY.digest,
                "policy_revision_id": identity.policy_revision_id,
                "voice_id": _VOICE.voice_id,
                "voice_revision": _VOICE.voice_revision,
                "voice_revision_id": _VOICE.voice_revision_id,
                "native_speaker_id": _VOICE.native_speaker_id,
                "binding_revision_id": identity.binding_revision_id,
                "node_id": identity.host_node_id,
                "gateway_id": identity.gateway_id,
                "instance_id": identity.instance_id,
                "instance_generation": identity.instance_generation,
                "observed_at": evidence.json()["observed_at"],
            }
            assert (
                http.get(f"{_EVIDENCE_PATH}?pool_id=asr-realtime", headers=_HEADERS).status_code
                == 422
            )
            assert http.get(selection + "&pool_id=tts-batch", headers=_HEADERS).status_code == 422
            response = http.post(
                _PREPARE_PATH,
                headers=_HEADERS,
                json=json.loads(request.request_document)["execution_request"],
            )
            assert response.status_code == 200, response.text
            assert http.get("/readyz").status_code == 200
            with (
                pytest.raises(WebSocketDisconnect) as insecure,
                http.websocket_connect(_STREAM_PATH, headers=_HEADERS),
            ):
                pytest.fail("The realtime gateway accepted a non-TLS stream")
            assert insecure.value.code == 1008
            with http.websocket_connect(_WSS_URL, headers=_HEADERS) as socket:
                socket.send_json(
                    event(
                        "stream.open",
                        attempt_id=identity.attempt_id,
                        submit_intent_id=identity.submit_intent_id,
                        fencing_token=identity.fencing_token,
                        input_kind="text",
                        input=None,
                        output={
                            "encoding": "pcm_s16le",
                            "sample_rate_hz": _SAMPLE_RATE,
                            "channels": 1,
                        },
                        input_credit_samples=0,
                        input_credit_codepoints=_CREDIT,
                        max_message_bytes=1024,
                    )
                )
                opened = socket.receive_json()
                assert opened["type"] == "stream.opened"
                assert opened["input_kind"] == "text"
                assert opened["input_credit_codepoints"] == _CREDIT
                assert opened["output_credit_samples"] == _SAMPLE_CAP
                if completion == "early-drain":
                    socket.send_json(event("stream.close", mode="drain", reason="session_end"))
                    with pytest.raises(WebSocketDisconnect) as refused:
                        socket.receive_json()
                    assert refused.value.code == 1008
                    return

                socket.send_bytes(b"SNX1")
                assert socket.receive_json()["error"]["code"] == "input_kind_mismatch"
                append = {
                    "attempt_id": identity.attempt_id,
                    "text_seq": 0,
                    "offset_codepoints": 0,
                    "text": _TEXT[:3],
                }
                socket.send_json(event("stream.text.append", **(append | {"text_seq": 1})))
                assert socket.receive_json()["error"]["code"] == "text_gap"
                socket.send_json(event("stream.text.append", **append))
                accepted = socket.receive_json()
                assert accepted["type"] == "stream.text.ack"
                assert accepted["accepted_through_codepoint"] == 3
                assert accepted["committed_through_codepoint"] == 0
                socket.send_json(
                    event(
                        "stream.text.append",
                        **(append | {"text_seq": 1, "offset_codepoints": 3, "text": _TEXT[3:]}),
                    )
                )
                assert socket.receive_json()["accepted_through_codepoint"] == len(_TEXT)
                socket.send_json(event("stream.text.append", **append))
                repeated = socket.receive_json()
                assert (
                    repeated | {"sent_at": accepted["sent_at"], "seq": accepted["seq"]} == accepted
                )
                socket.send_json(event("stream.text.append", **(append | {"text": "diverged"})))
                assert socket.receive_json()["error"]["code"] == "text_conflict"
                socket.send_json(
                    event(
                        "stream.text.commit",
                        attempt_id=identity.attempt_id,
                        text_seq=2,
                        through_codepoint=0,
                    )
                )
                unchanged = socket.receive_json()
                assert unchanged["committed_through_codepoint"] == 0
                assert unchanged["accepted_through_codepoint"] == len(_TEXT)
                clock_ns = 100
                socket.send_json(
                    event(
                        "stream.text.finish",
                        attempt_id=identity.attempt_id,
                        text_seq=3,
                        final_codepoint=len(_TEXT),
                    )
                )
                finished = socket.receive_json()
                assert finished["finished"] is True
                assert finished["committed_through_codepoint"] == len(_TEXT)
                if completion == "disconnect-before-first-pcm":
                    assert first_write_attempted.wait(5), "No binary write reached the transport"
                    socket.close(code=1001)
                    assert disconnected.wait(5), "Gateway did not observe the disconnect"
                    return

                pcm = b""
                for chunk_seq, sample_count in enumerate((496, 496, 208)):
                    header = struct.pack(
                        ">4sBBHIIQII",
                        b"SNX1",
                        1,
                        2,
                        0,
                        1,
                        chunk_seq,
                        len(pcm) // 2,
                        sample_count,
                        sample_count * 2,
                    )
                    message = socket.receive_bytes()
                    assert message[:32] == header
                    pcm += message[32:]
                assert pcm == _CHUNK
                samples = len(pcm) // 2
                assert _intervals(foundation) == [(0, samples)]

                deadline = time.monotonic() + 3
                while not db.query("SELECT * FROM gateway_realtime_tts_unit_terminals"):
                    assert time.monotonic() < deadline, "Native done was not persisted"
                    time.sleep(0.01)
                socket.send_json(
                    event(
                        "stream.output.ack",
                        consumed_through_sample=samples + 1,
                        credit_samples=_SAMPLE_CAP,
                    )
                )
                assert socket.receive_json()["error"]["code"] == "sample_mismatch"
                socket.send_json(
                    event(
                        "stream.output.ack",
                        consumed_through_sample=samples,
                        credit_samples=_SAMPLE_CAP + 1,
                    )
                )
                assert socket.receive_json()["error"]["code"] == "credit_exceeded"
                socket.send_json(
                    event(
                        "stream.output.ack",
                        consumed_through_sample=samples,
                        credit_samples=_SAMPLE_CAP,
                    )
                )
                with pytest.raises(WebSocketDisconnect) as closed:
                    socket.receive_json()
                assert closed.value.code == 1000

    async with _native(respond) as (port, native_calls):
        app = _configured_gateway(reader_foundation, request, port, tmp_path)
        await asyncio.to_thread(run_client, app)
        assert len(native_calls) == (0 if completion == "early-drain" else 1)
    assert observed_before_first_write == [], "PCM timing was recorded before transport completion"
    if completion == "early-drain":
        assert first_pcm_observations() == []
        assert db.query(f"SELECT * FROM {REALTIME_TTS_TEXT_EVENTS}") == []
    else:
        written = completion == "finish"
        assert first_pcm_observations() == [
            {
                "operation_id": request.identity.operation_id,
                "attempt_id": request.identity.attempt_id,
                "submit_intent_id": request.identity.submit_intent_id,
                "stream_epoch": 1,
                "outcome": "written" if written else "no_confirmed_write",
                "latency_ns": 200 if written else None,
                "frame_samples": 496 if written else 0,
            }
        ]
    assert db.query("SELECT * FROM execution_stop_evidence") == []
    assert counters(foundation) == counts
    with (
        foundation.connection("gateway") as gateway,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        gateway.execute(f"UPDATE {REALTIME_TTS_TEXT_EVENTS} SET finished = 0")
