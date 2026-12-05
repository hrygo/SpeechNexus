import asyncio
import json
import logging
import shutil
import ssl
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from http import HTTPStatus
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from speechnexus_contracts.execution_stream import parse
from speechnexus_contracts.execution_stream_models import StreamOpen
from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.http11 import Request, Response

from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_TASK_KIND,
    RealtimeStreamHandoff,
    SessionPlan,
    SessionUnavailableError,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_backend.speech.infrastructure.gateway_realtime_stream import (
    GatewayRealtimeStreamClient,
    GatewayRealtimeStreamError,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_tts_command
from speechnexus_gateway.application.execution_pcm import PcmInputClock

from .test_realtime_submit import _ASR, _handoff

_TOKEN = SecretStr("synthetic-gateway-stream-component")
_STREAM_PATH = "/internal/v1/executions/realtime/stream"
_PREPARE_PATH = "/internal/v1/executions/realtime/prepare"


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    binary = shutil.which("openssl")
    assert binary is not None
    directory = tmp_path_factory.mktemp("synthetic-gateway-stream-tls")
    certificate, key = directory / "certificate.pem", directory / "key.pem"
    subprocess.run(
        [
            binary,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Synthetic Gateway Stream TLS Test Only",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
        ],
        capture_output=True,
        check=True,
        timeout=10,
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certificate, key)
    return server, ssl.create_default_context(cafile=str(certificate))


@pytest.fixture
def handoff() -> RealtimeStreamHandoff:
    original = _handoff(_ASR)
    return replace(
        original,
        stages=original.stages[1:],
        command_document=json.dumps(
            {
                "task_kind": "asr_realtime",
                "input": {"encoding": "pcm_s16le", "sample_rate_hz": 24_000, "channels": 1},
            }
        ),
        limits_document=json.dumps(
            {"input_credit_samples": 4000, "max_message_bytes": 4096, "max_input_chunk_ms": 50}
        ),
    )


@pytest.fixture
def duplex_handoff(handoff: RealtimeStreamHandoff) -> RealtimeStreamHandoff:
    asr = {**json.loads(handoff.command_document), "binding_revision_id": "binding-asr"}
    tts = {
        "task_kind": "tts_realtime",
        "stage_roles": ["tts_talker"],
        "binding_revision_id": "binding-tts",
        "voice_revision_id": "voice-revision",
        "output": {"encoding": "pcm_s16le", "sample_rate_hz": 24_000, "channels": 1},
    }
    limits = {
        **json.loads(handoff.limits_document),
        "input_credit_codepoints": 40,
        "max_output_audio_ms": 1000,
    }
    effective = {
        "voice": {"id": "builtin-voice", "revision": "1"},
        "parameters": {
            "asr": _ASR,
            "tts": {
                "text_commit_mode": "explicit",
                "audio_delivery": "chunked",
                "language": "zh",
                "pronunciation_revision": None,
                "instructions": None,
                "speed": 1,
                "seed": None,
                "planner": {"max_chars": 40, "max_wait_ms": 1000},
            },
        },
    }
    talker = replace(
        handoff.stages[0],
        stage_id="stage-talker",
        stage_role="tts_talker",
        lease_id="lease-" + "3" * 64,
        pool_id="tts-realtime",
        instance_id="instance-talker",
        fencing_token=8,
    )
    return replace(
        handoff,
        stages=(talker, handoff.stages[0]),
        effective_configuration_document=json.dumps(effective),
        limits_document=json.dumps(limits),
        command_document=json.dumps(
            {"task_kind": REALTIME_DUPLEX_TASK_KIND, "components": {"asr": asr, "tts": tts}}
        ),
        submit_command_document=json.dumps(
            build_realtime_tts_command(
                SessionPlan(effective, limits, tts), handoff.connection_id, handoff.stream_epoch
            )
        ),
    )


def _request_handler(
    seen: list[dict[str, Any]], *, refused_kind: str | None = None
) -> httpx.MockTransport:
    def prepare(request: httpx.Request) -> httpx.Response:
        assert request.url.path == _PREPARE_PATH
        assert request.headers["authorization"] == f"Bearer {_TOKEN.get_secret_value()}"
        document = json.loads(request.content)
        seen.append(document)
        if document["command"]["kind"] == refused_kind:
            raise httpx.ReadTimeout("synthetic-private-preparation")
        receipt = dict(document)
        del receipt["command"]
        del receipt["max_output_audio_ms"]
        return httpx.Response(
            200,
            json={
                **receipt,
                "dispatched_at": None,
                "execution_state": "submitting",
                "cleanup_state": "pending",
                "idempotent_replay": False,
                "recorded_at": "2026-12-02T11:00:00Z",
            },
        )

    return httpx.MockTransport(prepare)


@asynccontextmanager
async def _client(
    base_url: str,
    transport: httpx.MockTransport,
    tls: ssl.SSLContext,
    *,
    timeout_seconds: float = 2,
) -> AsyncIterator[GatewayRealtimeStreamClient]:
    async with GatewayExecutionClient(
        base_url=base_url,
        credential=_TOKEN,
        timeout_seconds=2,
        max_retries=3,
        backoff_seconds=0,
        _transport=transport,
    ) as gateway:
        yield GatewayRealtimeStreamClient(
            gateway,
            base_url=base_url,
            credential=_TOKEN,
            timeout_seconds=timeout_seconds,
            ssl_context=tls,
            gateway_id="gateway-review",
            host_node_id="node-review",
        )


def _address(server: Server) -> str:
    assert server.sockets is not None
    [socket] = server.sockets
    return f"https://127.0.0.1:{socket.getsockname()[1]}"


async def _read_open(socket: ServerConnection) -> StreamOpen:
    event = parse("ExecutionStreamControlEvent", json.loads(await socket.recv()))
    assert event["type"] == "stream.open"
    return event


def _event(opening: StreamOpen, kind: str, seq: int) -> dict[str, Any]:
    return {
        "schema_version": opening["schema_version"],
        "type": kind,
        "operation_id": opening["operation_id"],
        "attempt_id": opening["attempt_id"],
        "stream_id": opening["stream_id"],
        "stream_epoch": opening["stream_epoch"],
        "sent_at": opening["sent_at"],
        "seq": seq,
    }


def _opened(opening: StreamOpen) -> dict[str, Any]:
    return {
        **_event(opening, "stream.opened", 0),
        "submit_intent_id": opening["submit_intent_id"],
        "fencing_token": opening["fencing_token"],
        "input_kind": opening["input_kind"],
        "input_credit_codepoints": opening["input_credit_codepoints"],
        "output_credit_samples": 24_000 if opening["input_kind"] == "text" else 0,
        "max_message_bytes": 3000,
        "input_credit_samples": min(opening["input_credit_samples"], 3000),
    }


async def test_prepares_original_review_and_transports_pcm_and_control_over_tls(
    handoff: RealtimeStreamHandoff,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    caplog: pytest.LogCaptureFixture,
) -> None:
    prepared: list[dict[str, Any]] = []
    wire: list[Any] = []
    pcm = b"\x01\x02\x03\x04"

    async def review(socket: ServerConnection) -> None:
        assert socket.request is not None
        wire.append((socket.request.path, socket.request.headers.get_all("authorization")))
        opening = await _read_open(socket)
        wire.append(opening)
        await socket.send(json.dumps(_opened(opening)))
        frame = await socket.recv()
        assert isinstance(frame, bytes)
        clock = PcmInputClock(stream_epoch=opening["stream_epoch"], max_message_bytes=3000)
        wire.append(clock.accept(frame, credit_samples=3000))
        await socket.send(
            json.dumps(
                {
                    **_event(opening, "stream.input.ack", 1),
                    "accepted_through_sample": 2,
                    "credit_samples": 3002,
                }
            )
        )
        wire.append(parse("ExecutionStreamControlEvent", json.loads(await socket.recv())))
        await socket.send(
            json.dumps(
                {
                    **_event(opening, "stream.asr.final", 2),
                    "segment_seq": 0,
                    "sample_span": {"start": 0, "end": 2},
                    "revision": 1,
                    "text": "片段",
                }
            )
        )
        wire.append(parse("ExecutionStreamControlEvent", json.loads(await socket.recv())))

    # A real loopback TLS socket exercises the authentication header and WebSocket stack.
    logger = logging.Logger("synthetic-gateway-stream-server")
    logger.disabled = True
    with caplog.at_level(logging.DEBUG):
        async with (
            serve(review, "127.0.0.1", 0, ssl=tls[0], logger=logger) as server,
            _client(_address(server), _request_handler(prepared), tls[1]) as client,
            client.open(handoff) as stream,
        ):
            assert stream.opened["input_credit_samples"] == 3000
            assert stream.max_pcm_chunk_bytes == 2400
            with pytest.raises(GatewayRealtimeStreamError, match="bounds"):
                await stream.send_pcm(b"\x00\x01" * 1201, start_sample=0, chunk_seq=0)
            await stream.send_pcm(pcm, start_sample=0, chunk_seq=0)
            assert (await stream.receive())["type"] == "stream.input.ack"
            await stream.commit(0, 0, 2)
            final = await stream.receive()
            assert final["type"] == "stream.asr.final" and final["text"] == "片段"
            await stream.close("drain")

    [request] = prepared
    [handshake, opening, received_pcm, commit, closing] = wire
    assert handshake == (_STREAM_PATH, [f"Bearer {_TOKEN.get_secret_value()}"])
    assert opening["attempt_id"] == request["attempt_id"] == handoff.attempt_id
    assert opening["operation_id"] == request["operation_id"] == handoff.operation_id
    assert opening["submit_intent_id"] == request["submit_intent_id"]
    assert opening["fencing_token"] == request["fencing_token"] == handoff.stages[0].fencing_token
    assert opening["input_credit_samples"] == 4000
    assert opening["max_message_bytes"] == 4096
    assert request["command"]["audio"] == {"stream_id": handoff.connection_id, "stream_epoch": 1}
    assert request["command"]["stage_role"] == "asr_review"
    assert received_pcm == pcm
    assert commit["type"] == "stream.asr.commit" and commit["seq"] == 1
    assert commit["sample_span"] == {"start": 0, "end": 2}
    assert closing["type"] == "stream.close" and closing["mode"] == "drain" and closing["seq"] == 2
    assert _TOKEN.get_secret_value() not in caplog.text
    assert "片段" not in caplog.text


async def test_refuses_redirect_and_does_not_reconnect(
    handoff: RealtimeStreamHandoff, tls: tuple[ssl.SSLContext, ssl.SSLContext]
) -> None:
    prepared: list[dict[str, Any]] = []
    requested: list[str] = []

    def redirect(socket: ServerConnection, request: Request) -> Response:
        requested.append(request.path)
        response = socket.respond(HTTPStatus.TEMPORARY_REDIRECT, "synthetic-private-redirect")
        response.headers["Location"] = "/other"
        return response

    async def unexpected(socket: ServerConnection) -> None:
        pytest.fail("A rejected upgrade cannot enter the server handler")

    async with (
        serve(unexpected, "127.0.0.1", 0, ssl=tls[0], process_request=redirect) as server,
        _client(_address(server), _request_handler(prepared), tls[1]) as client,
    ):
        with pytest.raises(GatewayRealtimeStreamError, match=r"^Gateway stream handshake failed$"):
            async with client.open(handoff):
                pytest.fail("A redirect cannot open a stream")
    assert len(prepared) == 1
    assert requested == [_STREAM_PATH]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"attempt_id": "wrong-attempt"}, "different identity"),
        ({"submit_intent_id": "wrong-intent"}, "was not confirmed"),
        ({"fencing_token": 99}, "was not confirmed"),
        ({"max_message_bytes": 5000}, "was not confirmed"),
        ({"input_credit_samples": 5000}, "was not confirmed"),
    ],
)
async def test_rejects_mismatched_opened(
    handoff: RealtimeStreamHandoff,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    change: dict[str, Any],
    message: str,
) -> None:
    count = 0

    async def review(socket: ServerConnection) -> None:
        nonlocal count
        count += 1
        await socket.send(json.dumps({**_opened(await _read_open(socket)), **change}))

    async with (
        serve(review, "127.0.0.1", 0, ssl=tls[0]) as server,
        _client(_address(server), _request_handler([]), tls[1]) as client,
    ):
        with pytest.raises(GatewayRealtimeStreamError, match=message):
            async with client.open(handoff):
                pytest.fail("Mismatched Gateway response cannot authorize PCM")
    assert count == 1


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"operation_id": "wrong-operation"}, "different identity"),
        ({"stream_epoch": 2}, "different identity"),
        ({"seq": 0}, "Unexpected Gateway stream control sequence"),
        ({"extra": "private-field"}, "Invalid Gateway stream control"),
        ({"text": "界" * 1000}, "Invalid Gateway stream control"),
    ],
)
async def test_rejects_unbound_or_invalid_result_after_open(
    handoff: RealtimeStreamHandoff,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    change: dict[str, Any],
    message: str,
) -> None:
    async def review(socket: ServerConnection) -> None:
        opening = await _read_open(socket)
        await socket.send(json.dumps(_opened(opening)))
        await socket.send(
            json.dumps(
                {
                    **_event(opening, "stream.asr.final", 1),
                    "segment_seq": 0,
                    "sample_span": {"start": 0, "end": 2},
                    "revision": 1,
                    "text": "synthetic-asr",
                    **change,
                },
                ensure_ascii=False,
            )
        )

    async with (
        serve(review, "127.0.0.1", 0, ssl=tls[0]) as server,
        _client(_address(server), _request_handler([]), tls[1]) as client,
        client.open(handoff) as stream,
    ):
        with pytest.raises(GatewayRealtimeStreamError, match=message):
            await stream.receive()


async def test_prepare_outcome_unknown_is_attempted_once(
    handoff: RealtimeStreamHandoff, tls: tuple[ssl.SSLContext, ssl.SSLContext]
) -> None:
    prepared: list[dict[str, Any]] = []
    async with _client(
        "https://127.0.0.1", _request_handler(prepared, refused_kind="asr"), tls[1]
    ) as client:
        with pytest.raises(GatewayRealtimeStreamError, match="preparation was not confirmed"):
            async with client.open(handoff):
                pytest.fail("Outcome-unknown preparation cannot open a stream")
    assert len(prepared) == 1


async def test_rejects_multi_stage_recipe_before_preparing(
    handoff: RealtimeStreamHandoff, tls: tuple[ssl.SSLContext, ssl.SSLContext]
) -> None:
    prepared: list[dict[str, Any]] = []
    async with _client("https://127.0.0.1", _request_handler(prepared), tls[1]) as client:
        with pytest.raises(SessionUnavailableError):
            async with client.open(replace(handoff, stages=_handoff(_ASR).stages)):
                pytest.fail("Review transport cannot authorize an unserved preview stage")
    assert prepared == []


@pytest.mark.parametrize(
    ("gateway_id", "host_node_id"),
    [("wrong-gateway", "node-review"), ("gateway-review", "wrong-host")],
)
async def test_rejects_handoff_outside_the_configured_gateway_scope(
    handoff: RealtimeStreamHandoff,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    gateway_id: str,
    host_node_id: str,
) -> None:
    prepared: list[dict[str, Any]] = []
    wrong_stage = replace(handoff.stages[0], gateway_id=gateway_id, host_node_id=host_node_id)
    async with _client("https://127.0.0.1", _request_handler(prepared), tls[1]) as client:
        with pytest.raises(SessionUnavailableError):
            async with client.open(replace(handoff, stages=(wrong_stage,))):
                pytest.fail("Handoff must stay within the configured Gateway scope")
    assert prepared == []


async def test_duplex_uses_both_original_submits_over_the_configured_tls_origin(
    duplex_handoff: RealtimeStreamHandoff, tls: tuple[ssl.SSLContext, ssl.SSLContext]
) -> None:
    prepared: list[dict[str, Any]] = []
    openings: dict[str, StreamOpen] = {}
    received: dict[str, str] = {}
    closed = {kind: asyncio.Event() for kind in ("pcm", "text")}

    async def gateway(socket: ServerConnection) -> None:
        assert socket.request is not None
        assert socket.request.path == _STREAM_PATH
        assert socket.request.headers.get_all("authorization") == [
            f"Bearer {_TOKEN.get_secret_value()}"
        ]
        opening = await _read_open(socket)
        kind = opening["input_kind"]
        openings[kind] = opening
        await socket.send(json.dumps(_opened(opening)))
        control = parse("ExecutionStreamControlEvent", json.loads(await socket.recv()))
        received[kind] = control["type"]
        await socket.wait_closed()
        closed[kind].set()

    async with (
        serve(gateway, "127.0.0.1", 0, ssl=tls[0]) as server,
        _client(_address(server), _request_handler(prepared), tls[1]) as client,
    ):
        async with client.open_duplex(duplex_handoff) as (asr, tts):
            assert asr.opened["input_kind"] == "pcm" and asr.max_pcm_chunk_bytes == 2400
            assert tts.opened["input_kind"] == "text"
            assert tts.opened["output_credit_samples"] == 24_000
            await asr.commit(0, 0, 2)
            await tts.append_text(0, 0, "合成")
        async with asyncio.timeout(2):
            await asyncio.gather(*(event.wait() for event in closed.values()))

    asr_request, tts_request = prepared
    assert (asr_request["binding_revision_id"], tts_request["binding_revision_id"]) == (
        "binding-asr",
        "binding-tts",
    )
    for kind, request in (("pcm", asr_request), ("text", tts_request)):
        opening = openings[kind]
        assert opening["stream_id"] == duplex_handoff.connection_id
        assert opening["stream_epoch"] == duplex_handoff.stream_epoch
        for field in ("operation_id", "attempt_id", "submit_intent_id", "fencing_token"):
            assert opening[field] == request[field]
    assert openings["pcm"]["input"] == openings["text"]["output"]
    assert received == {"pcm": "stream.asr.commit", "text": "stream.text.append"}


@pytest.mark.parametrize("stalled", [False, True], ids=["wrong-fence", "timeout"])
async def test_duplex_closes_both_sockets_when_the_second_stage_cannot_open(
    duplex_handoff: RealtimeStreamHandoff,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    stalled: bool,
) -> None:
    prepared: list[dict[str, Any]] = []
    closed = {kind: asyncio.Event() for kind in ("pcm", "text")}

    async def gateway(socket: ServerConnection) -> None:
        opening = await _read_open(socket)
        kind = opening["input_kind"]
        if kind == "pcm":
            await socket.send(json.dumps(_opened(opening)))
        elif not stalled:
            await socket.send(json.dumps({**_opened(opening), "fencing_token": 99}))
        await socket.wait_closed()
        closed[kind].set()

    async with (
        serve(gateway, "127.0.0.1", 0, ssl=tls[0]) as server,
        _client(_address(server), _request_handler(prepared), tls[1], timeout_seconds=1) as client,
    ):
        error = TimeoutError if stalled else GatewayRealtimeStreamError
        with pytest.raises(error):
            async with client.open_duplex(duplex_handoff):
                pytest.fail("A partial duplex cannot carry public media")
        async with asyncio.timeout(2):
            await asyncio.gather(*(event.wait() for event in closed.values()))
    assert [request["command"]["kind"] for request in prepared] == ["asr", "tts"]


async def test_duplex_does_not_start_a_stream_when_second_prepare_is_unconfirmed(
    duplex_handoff: RealtimeStreamHandoff, tls: tuple[ssl.SSLContext, ssl.SSLContext]
) -> None:
    prepared: list[dict[str, Any]] = []
    handshakes: list[str] = []

    def record(socket: ServerConnection, request: Request) -> Response:
        handshakes.append(request.path)
        return socket.respond(HTTPStatus.SERVICE_UNAVAILABLE, "Unexpected stream handshake")

    async def closed(socket: ServerConnection) -> None:
        await socket.wait_closed()

    async with (
        serve(closed, "127.0.0.1", 0, ssl=tls[0], process_request=record) as server,
        _client(_address(server), _request_handler(prepared, refused_kind="tts"), tls[1]) as client,
    ):
        with pytest.raises(GatewayRealtimeStreamError, match="preparation was not confirmed"):
            async with client.open_duplex(duplex_handoff):
                pytest.fail("An unconfirmed preparation cannot start either stream")

    assert not handshakes
    assert [request["command"]["kind"] for request in prepared] == ["asr", "tts"]


@pytest.mark.parametrize(
    "mismatch", [{"gateway_id": "another-gateway"}, {"host_node_id": "elsewhere"}]
)
async def test_duplex_checks_both_placements_before_either_prepare(
    duplex_handoff: RealtimeStreamHandoff,
    tls: tuple[ssl.SSLContext, ssl.SSLContext],
    mismatch: dict[str, Any],
) -> None:
    prepared: list[dict[str, Any]] = []
    talker, review = duplex_handoff.stages
    handoff = replace(duplex_handoff, stages=(replace(talker, **mismatch), review))
    async with _client("https://127.0.0.1", _request_handler(prepared), tls[1]) as client:
        with pytest.raises(SessionUnavailableError):
            async with client.open_duplex(handoff):
                pytest.fail("A stage outside the Gateway scope cannot open either stream")
    assert prepared == []


async def test_rejects_plaintext_and_unverified_peer() -> None:
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.check_hostname = False
    with pytest.raises(ValueError, match="requires an HTTPS origin"):
        async with _client("http://127.0.0.1", _request_handler([]), tls):
            pytest.fail("Plaintext must be refused at client construction")
    with pytest.raises(ValueError, match="requires a verified TLS peer"):
        async with _client("https://127.0.0.1", _request_handler([]), tls):
            pytest.fail("An insecure context must be refused at client construction")
