"""Bounded, structurally verified TTS responses without GPU models."""

import asyncio
import base64
import io
import json
import wave
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, replace
from pathlib import Path

import httpx
import pytest

from speechnexus_gateway.domain.tts import (
    RealtimeTtsExecutionTarget,
    TtsCallError,
    TtsEngineFormat,
    TtsExecutionTarget,
    TtsFailure,
    TtsPolicy,
    TtsRequest,
)
from speechnexus_gateway.infrastructure import vllm_tts
from speechnexus_gateway.infrastructure.vllm_tts import (
    VllmTtsEndpoint,
    VllmTtsSynthesizer,
    load_controlled_realtime_tts_endpoint,
    load_controlled_tts_endpoint,
)

ENDPOINT = VllmTtsEndpoint("127.0.0.1", 8000, "synthetic-tts", "binding-1")
POLICY = TtsPolicy("config-1", "Vivian")
REQUEST = TtsRequest("request-1", "合成 synthetic.")
PCM = b"\x01\x00" * 2400
MEDIA = {TtsEngineFormat.WAV: "audio/wav", TtsEngineFormat.PCM: "audio/pcm"}
STREAM_POLICY = replace(POLICY, engine_format=TtsEngineFormat.PCM)
TARGET = RealtimeTtsExecutionTarget(
    "node-1", "gateway-1", "tts-realtime", "engine-1", 1, "binding-1"
)
STREAM_ENDPOINT = replace(ENDPOINT, bearer_token="a" * 64, execution_target=TARGET)
TOKEN_USAGE = {
    "input_tokens": 3,
    "output_tokens": 12,
    "total_tokens": 15,
    "input_token_details": {"text_tokens": 3, "audio_tokens": 0},
}


def _speech_sse(kind: str, **fields: object) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **fields})}\n\n".encode()


def _speech_pcm(pcm: bytes, **fields: object) -> bytes:
    return _speech_sse(
        "speech.audio.delta",
        **{
            "audio": base64.b64encode(pcm).decode(),
            "response_format": "pcm",
            "sample_rate": 24000,
            "channels": 1,
            **fields,
        },
    )


SPEECH_DONE = _speech_sse("speech.audio.done", usage=TOKEN_USAGE)


async def test_retirement_query_uses_only_the_original_controlled_target() -> None:
    unit_id = "rtt-" + "c" * 64
    reads: list[httpx.Request] = []

    def read(request: httpx.Request) -> httpx.Response:
        reads.append(request)
        return httpx.Response(
            200,
            json={"request_id": unit_id, "retired": True},
            headers={"cache-control": "no-store"},
        )

    engine = VllmTtsSynthesizer(STREAM_ENDPOINT, transport=httpx.MockTransport(read))
    assert await engine.observe_realtime_retirement(unit_id, target=TARGET) is True
    assert len(reads) == 1
    request = reads[0]
    assert request.method == "GET" and not request.content
    assert request.url.host == STREAM_ENDPOINT.address
    assert request.url.path == f"/v1/nexus/realtime-tts/units/{unit_id}/retirement"
    assert request.headers["authorization"] == f"Bearer {STREAM_ENDPOINT.bearer_token}"
    assert (
        await engine.observe_realtime_retirement(
            unit_id, target=replace(TARGET, instance_generation=2)
        )
        is None
    )
    assert await engine.observe_realtime_retirement("../other", target=TARGET) is None
    assert len(reads) == 1


@pytest.mark.parametrize(
    ("status", "body", "cache_control", "expected"),
    [
        (200, {"retired": False}, "no-store", False),
        (200, {"retired": None}, "no-store", None),
        (200, {"retired": 1}, "no-store", None),
        (200, {"retired": "true"}, "no-store", None),
        (200, {"retired": True, "request_id": "rtt-" + "b" * 64}, "no-store", None),
        (200, {"retired": True, "extra": False}, "no-store", None),
        (200, {"retired": True}, "max-age=60", None),
        (200, {"retired": True, "extra": "x" * 600}, "no-store", None),
        (401, {"retired": True}, "no-store", None),
        (307, {"retired": True}, "no-store", None),
    ],
)
async def test_retirement_query_rejects_unverified_responses(
    status: int, body: dict[str, object], cache_control: str, expected: bool | None
) -> None:
    unit_id = "rtt-" + "c" * 64
    calls = 0

    def read(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            status,
            json={"request_id": unit_id, **body},
            headers={"cache-control": cache_control, "location": "http://127.0.0.1:9000/wrong"},
        )

    engine = VllmTtsSynthesizer(STREAM_ENDPOINT, transport=httpx.MockTransport(read))
    assert await engine.observe_realtime_retirement(unit_id, target=TARGET) is expected
    assert calls == 1


async def test_realtime_tts_delivers_pcm_before_native_terminal_over_tcp() -> None:
    requests: list[dict[str, object]] = []
    first_received = asyncio.Event()
    allow_terminal = asyncio.Event()
    server_finished = asyncio.Event()
    pcm_chunks: list[bytes] = []
    in_send_guard = False

    @asynccontextmanager
    async def send_guard() -> AsyncIterator[None]:
        nonlocal in_send_guard
        in_send_guard = True
        try:
            yield
        finally:
            in_send_guard = False

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            assert in_send_guard
            request_line, *header_lines, _, _ = headers.lower().split(b"\r\n")
            assert request_line == b"post /v1/audio/speech http/1.1"
            values = dict(line.split(b": ", 1) for line in header_lines)
            assert values[b"accept"] == b"text/event-stream"
            assert values[b"accept-encoding"] == b"identity"
            assert values[b"x-request-id"] == b"request-1"
            assert values[b"authorization"] == b"bearer " + b"a" * 64
            requests.append(json.loads(await reader.readexactly(int(values[b"content-length"]))))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
                + _speech_pcm(PCM[:48])
            )
            await writer.drain()
            await allow_terminal.wait()
            writer.write(_speech_pcm(PCM[48:]) + SPEECH_DONE)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            server_finished.set()

    async def receive_pcm(pcm: bytes) -> None:
        assert not in_send_guard
        pcm_chunks.append(pcm)
        first_received.set()

    async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
        endpoint = replace(STREAM_ENDPOINT, port=server.sockets[0].getsockname()[1])
        synthesizer = VllmTtsSynthesizer(endpoint)
        task = asyncio.create_task(
            synthesizer.stream_pcm(
                REQUEST,
                STREAM_POLICY,
                target=TARGET,
                on_pcm=receive_pcm,
                cancelled=lambda: False,
                send_guard=send_guard,
            )
        )
        try:
            await asyncio.wait_for(first_received.wait(), 3)
            assert pcm_chunks == [PCM[:48]]
            assert not task.done()
            allow_terminal.set()
            result = await asyncio.wait_for(task, 3)
        finally:
            allow_terminal.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if requests:
                await asyncio.wait_for(server_finished.wait(), 3)

    assert len(requests) == 1
    assert requests[0] == {
        "model": "synthetic-tts",
        "input": "合成 synthetic.",
        "voice": "Vivian",
        "task_type": "CustomVoice",
        "response_format": "pcm",
        "sample_rate": 24000,
        "speed": 1.0,
        "stream_format": "sse",
    }
    assert pcm_chunks == [PCM[:48], PCM[48:]]
    assert result.request_id == REQUEST.request_id
    assert result.sample_count == len(PCM) // 2 and result.sample_rate_hz == 24000
    assert result.policy_digest == STREAM_POLICY.digest


def wav_bytes(
    pcm: bytes,
    *,
    rate: int = 24000,
    channels: int = 1,
    width: int = 2,
    audio_format: int = 1,
) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(width)
        writer.setframerate(rate)
        writer.writeframes(pcm)
    payload = bytearray(output.getvalue())
    if audio_format != 1:
        payload[20:22] = audio_format.to_bytes(2, "little")
    return bytes(payload)


def riff(*chunks: tuple[bytes, bytes]) -> bytes:
    body = b"".join(
        chunk_id + len(data).to_bytes(4, "little") + data + (b"\x00" if len(data) % 2 else b"")
        for chunk_id, data in chunks
    )
    return b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WAVE" + body


def fmt_chunk(
    *, rate: int = 24000, channels: int = 1, width: int = 2, audio_format: int = 1
) -> tuple[bytes, bytes]:
    return (
        b"fmt ",
        (
            audio_format.to_bytes(2, "little")
            + channels.to_bytes(2, "little")
            + rate.to_bytes(4, "little")
            + (rate * channels * width).to_bytes(4, "little")
            + (channels * width).to_bytes(2, "little")
            + (width * 8).to_bytes(2, "little")
        ),
    )


class Chunks(httpx.AsyncByteStream):
    def __init__(self, data: bytes, *, size: int = 4096) -> None:
        self.data = data
        self.size = size
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for offset in range(0, len(self.data), self.size):
            yield self.data[offset : offset + self.size]

    async def aclose(self) -> None:
        self.closed = True


class WaitingStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self.started.set()
        yield b"RI"
        await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


def _stream_client(
    stream: httpx.AsyncByteStream,
    requests: list[httpx.Request],
    *,
    headers: dict[str, str] | None = None,
) -> VllmTtsSynthesizer:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200, headers={"Content-Type": "text/event-stream", **(headers or {})}, stream=stream
        )

    return VllmTtsSynthesizer(STREAM_ENDPOINT, transport=httpx.MockTransport(handle))


@pytest.mark.parametrize(
    ("tail", "expected"),
    [
        (b"", TtsFailure.RESPONSE_INVALID),
        (SPEECH_DONE[:-1], TtsFailure.RESPONSE_INVALID),
        (SPEECH_DONE + SPEECH_DONE, TtsFailure.RESPONSE_INVALID),
        (SPEECH_DONE + _speech_pcm(PCM), TtsFailure.RESPONSE_INVALID),
        (_speech_sse("speech.audio.done"), TtsFailure.RESPONSE_INVALID),
        (
            _speech_sse("speech.audio.done", truncated=True, usage=TOKEN_USAGE),
            TtsFailure.OUTPUT_TRUNCATED,
        ),
        (
            _speech_sse(
                "speech.audio.error",
                error={
                    "message": "private synthetic details",
                    "partial_audio": True,
                    "action": "discard",
                },
            ),
            TtsFailure.RESPONSE_INVALID,
        ),
        (_speech_pcm(PCM, channels=True) + SPEECH_DONE, TtsFailure.RESPONSE_INVALID),
        (_speech_pcm(PCM, sample_rate=8000) + SPEECH_DONE, TtsFailure.RESPONSE_INVALID),
        (_speech_pcm(PCM, audio="!!!!") + SPEECH_DONE, TtsFailure.RESPONSE_INVALID),
        (_speech_pcm(b"\x00") + SPEECH_DONE, TtsFailure.RESPONSE_INVALID),
        (_speech_pcm(PCM) + SPEECH_DONE, TtsFailure.OUTPUT_LIMIT_EXCEEDED),
        (
            b"event: speech.audio.delta\ndata: " + b"A" * 75000,
            TtsFailure.OUTPUT_LIMIT_EXCEEDED,
        ),
    ],
)
async def test_realtime_tts_rejects_invalid_or_incomplete_tail(
    tail: bytes, expected: TtsFailure
) -> None:
    requests: list[httpx.Request] = []
    chunks: list[bytes] = []
    # Positive PCM before an invalid tail remains provisional at the caller.
    stream = Chunks(_speech_pcm(PCM) + tail, size=351)
    policy = replace(STREAM_POLICY, max_audio_ms=100)

    async def receive(pcm: bytes) -> None:
        chunks.append(pcm)

    with pytest.raises(TtsCallError) as error:
        await _stream_client(stream, requests).stream_pcm(
            REQUEST,
            policy,
            target=TARGET,
            on_pcm=receive,
            cancelled=lambda: False,
            send_guard=nullcontext,
        )
    assert error.value.code is expected and error.value.request_may_have_run
    assert len(requests) == 1 and stream.closed and chunks == [PCM]
    assert "private synthetic details" not in str(error.value)


class _GatedPcmStream(httpx.AsyncByteStream):
    def __init__(self) -> None:
        self.read_next = asyncio.Event()
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _speech_pcm(PCM).replace(b"\n", b"\r\n")
        self.read_next.set()
        yield _speech_pcm(PCM) + SPEECH_DONE

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.parametrize("cancel_while_blocked", [False, True])
async def test_realtime_tts_does_not_read_ahead_of_pcm_consumer(cancel_while_blocked: bool) -> None:
    stream = _GatedPcmStream()
    requests: list[httpx.Request] = []
    callback_started = asyncio.Event()
    allow_read = asyncio.Event()
    cancelled = asyncio.Event()

    async def receive(_: bytes) -> None:
        callback_started.set()
        await allow_read.wait()

    task = asyncio.create_task(
        _stream_client(stream, requests).stream_pcm(
            REQUEST,
            STREAM_POLICY,
            target=TARGET,
            on_pcm=receive,
            cancelled=cancelled.is_set,
            send_guard=nullcontext,
        )
    )
    try:
        await asyncio.wait_for(callback_started.wait(), 2)
        assert not stream.read_next.is_set()
        if cancel_while_blocked:
            cancelled.set()
            with pytest.raises(TtsCallError) as error:
                await asyncio.wait_for(task, 2)
            assert error.value.code is TtsFailure.CANCELLED and error.value.request_may_have_run
            assert not stream.read_next.is_set()
        else:
            allow_read.set()
            terminal = await asyncio.wait_for(task, 2)
            assert stream.read_next.is_set() and terminal.sample_count == len(PCM)
        assert stream.closed and len(requests) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_realtime_tts_refuses_wrong_target_or_response_correlation() -> None:
    requests: list[httpx.Request] = []
    stream = Chunks(_speech_pcm(PCM) + SPEECH_DONE)
    client = _stream_client(stream, requests, headers={"X-Request-ID": "other-request"})

    async def receive(_: bytes) -> None:
        pytest.fail("unverified PCM reached the callback")

    with pytest.raises(ValueError, match="admitted target"):
        await client.stream_pcm(
            REQUEST,
            STREAM_POLICY,
            target=replace(TARGET, instance_generation=2),
            on_pcm=receive,
            cancelled=lambda: False,
            send_guard=nullcontext,
        )
    assert not requests
    with pytest.raises(TtsCallError) as error:
        await client.stream_pcm(
            REQUEST,
            STREAM_POLICY,
            target=TARGET,
            on_pcm=receive,
            cancelled=lambda: False,
            send_guard=nullcontext,
        )
    assert error.value.code is TtsFailure.RESPONSE_INVALID and stream.closed
    assert len(requests) == 1


async def test_realtime_tts_refuses_native_dispatch_when_send_guard_denies() -> None:
    requests: list[httpx.Request] = []

    @asynccontextmanager
    async def refuse() -> AsyncIterator[None]:
        if not requests:
            raise ValueError("test authority refused")
        yield

    async def receive(_: bytes) -> None:
        pytest.fail("a refused send cannot emit PCM")

    with pytest.raises(ValueError, match="test authority refused"):
        await _stream_client(Chunks(SPEECH_DONE), requests).stream_pcm(
            REQUEST,
            STREAM_POLICY,
            target=TARGET,
            on_pcm=receive,
            cancelled=lambda: False,
            send_guard=refuse,
        )
    assert not requests


async def test_realtime_tts_header_timeout_releases_send_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(vllm_tts, "_REALTIME_TTS_HEADER_TIMEOUT_SECONDS", 0.05)
    received = asyncio.Event()
    released = asyncio.Event()

    @asynccontextmanager
    async def hold() -> AsyncIterator[None]:
        try:
            yield
        finally:
            released.set()

    async def accept(_: httpx.Request) -> httpx.Response:
        received.set()
        await asyncio.Event().wait()
        pytest.fail("unfinished request cannot return HTTP headers")

    async def receive(_: bytes) -> None:
        pytest.fail("unfinished HTTP handshake cannot emit PCM")

    client = VllmTtsSynthesizer(STREAM_ENDPOINT, transport=httpx.MockTransport(accept))
    with pytest.raises(TtsCallError) as error:
        await asyncio.wait_for(
            client.stream_pcm(
                REQUEST,
                STREAM_POLICY,
                target=TARGET,
                on_pcm=receive,
                cancelled=lambda: False,
                send_guard=hold,
            ),
            2,
        )
    assert received.is_set() and released.is_set()
    assert error.value.code is TtsFailure.DEADLINE_EXCEEDED and error.value.request_may_have_run


def test_controlled_tts_descriptors_cannot_cross_file_and_realtime_pools(tmp_path: Path) -> None:
    path = tmp_path / "private.json"
    path.touch(mode=0o600)
    descriptor = {
        "protocol": "vllm_api_key_v1",
        "address": "127.0.0.1",
        "port": 8000,
        "served_model": "synthetic-tts",
        "bearer_token": "a" * 64,
        "target": asdict(TARGET),
    }
    path.write_text(json.dumps(descriptor), encoding="utf-8")
    assert load_controlled_realtime_tts_endpoint(path).execution_target == TARGET
    with pytest.raises(ValueError, match="descriptor"):
        load_controlled_tts_endpoint(path)
    batch = TtsExecutionTarget("node-1", "gateway-1", "tts-batch", "engine-1", 1, "binding-1")
    descriptor["target"] = asdict(batch)
    path.write_text(json.dumps(descriptor), encoding="utf-8")
    assert load_controlled_tts_endpoint(path).execution_target == batch
    with pytest.raises(ValueError, match="descriptor"):
        load_controlled_realtime_tts_endpoint(path)


def client_for(
    stream: httpx.AsyncByteStream,
    requests: list[httpx.Request],
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
    media_type: str = "audio/wav",
) -> VllmTtsSynthesizer:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status,
            headers={
                "content-type": media_type,
                "x-audio-sample-rate": "24000",
                "x-audio-channels": "1",
                **(headers or {}),
            },
            stream=stream,
        )

    return VllmTtsSynthesizer(ENDPOINT, transport=httpx.MockTransport(handle))


async def test_wav_response_is_normalized_and_request_is_frozen() -> None:
    requests: list[httpx.Request] = []
    stream = Chunks(wav_bytes(PCM), size=7)
    result = await client_for(stream, requests).synthesize(REQUEST, POLICY, cancelled=lambda: False)
    assert result.request_id == "request-1"
    assert result.engine_media_type == "audio/wav"
    assert result.pcm16 == PCM and result.sample_rate_hz == 24000
    assert result.channels == 1 and result.duration_ms == 100
    assert result.policy_digest == POLICY.digest and stream.closed
    assert "synthetic" not in repr(result)
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path == "/v1/audio/speech"
    assert request.headers["accept"] == "audio/wav"
    assert request.headers["accept-encoding"] == "identity"
    assert request.headers["x-request-id"] == "request-1"
    document = json.loads(request.content)
    assert document == {
        "model": "synthetic-tts",
        "input": "合成 synthetic.",
        "voice": "Vivian",
        "task_type": "CustomVoice",
        "response_format": "wav",
        "sample_rate": 24000,
        "speed": 1.0,
    }


async def test_pcm_response_with_instructions_matches_the_declared_shape() -> None:
    requests: list[httpx.Request] = []
    policy = replace(POLICY, engine_format=TtsEngineFormat.PCM, instructions="慢一点")
    result = await client_for(
        Chunks(b"\x02\x00" * 800), requests, media_type="audio/pcm"
    ).synthesize(REQUEST, policy, cancelled=lambda: False)
    assert result.engine_media_type == "audio/pcm"
    assert result.pcm16 == b"\x02\x00" * 800 and result.duration_ms == 33
    document = json.loads(requests[0].content)
    assert document["instructions"] == "慢一点"
    assert document["response_format"] == "pcm"
    without_instructions = json.loads(
        await _body_for(replace(POLICY, engine_format=TtsEngineFormat.PCM))
    )
    assert "instructions" not in without_instructions


async def _body_for(policy: TtsPolicy) -> bytes:
    requests: list[httpx.Request] = []
    await client_for(Chunks(b"\x00\x00" * 2400), requests, media_type="audio/pcm").synthesize(
        REQUEST, policy, cancelled=lambda: False
    )
    return requests[0].content


async def test_language_and_seed_are_forwarded_only_when_declared() -> None:
    declared = json.loads(
        await _body_for(replace(POLICY, engine_format=TtsEngineFormat.PCM, language="en", seed=7))
    )
    assert declared["language"] == "English"
    assert declared["seed"] == 7
    regional = json.loads(
        await _body_for(replace(POLICY, engine_format=TtsEngineFormat.PCM, language="zh-CN"))
    )
    assert regional["language"] == "Chinese"
    absent = json.loads(await _body_for(replace(POLICY, engine_format=TtsEngineFormat.PCM)))
    assert "language" not in absent
    assert "seed" not in absent


@pytest.mark.parametrize(
    "change",
    [
        "status",
        "redirect",
        "content_type",
        "encoding",
        "sample_rate_header",
        "channels_header",
        "missing_rate_header",
        "missing_channels_header",
        "truncated",
        "wrong_rate",
        "stereo",
        "width8",
        "non_pcm_format",
        "missing_data",
        "odd_data",
        "declared_size",
        "chunk_overrun",
    ],
)
async def test_corrupt_or_unverifiable_wav_responses_never_become_success(change: str) -> None:
    status = 200
    headers: dict[str, str] = {}
    payload = wav_bytes(PCM)
    media_type = "audio/wav"
    if change == "status":
        status = 500
    elif change == "redirect":
        status = 307
        headers["location"] = "http://untrusted.invalid/private"
    elif change == "content_type":
        media_type = "application/json"
    elif change == "encoding":
        headers["content-encoding"] = "br"
    elif change == "sample_rate_header":
        headers["x-audio-sample-rate"] = "8000"
    elif change == "channels_header":
        headers["x-audio-channels"] = "2"
    elif change == "missing_rate_header":
        headers["x-audio-sample-rate"] = ""
    elif change == "missing_channels_header":
        headers["x-audio-channels"] = ""
    elif change == "truncated":
        headers["x-audio-truncated"] = "true"
    elif change == "wrong_rate":
        payload = wav_bytes(PCM, rate=8000)
    elif change == "stereo":
        payload = wav_bytes(PCM, channels=2)
    elif change == "width8":
        payload = wav_bytes(PCM, width=1)
    elif change == "non_pcm_format":
        payload = wav_bytes(PCM, audio_format=3)
    elif change == "missing_data":
        payload = riff(fmt_chunk())
    elif change == "odd_data":
        payload = riff(fmt_chunk(), (b"data", b"\x00\x00\x00"))
    elif change == "declared_size":
        patched = bytearray(payload)
        patched[4:8] = (len(payload) + 4096).to_bytes(4, "little")
        payload = bytes(patched)
    else:
        patched = bytearray(payload)
        patched[40:44] = (len(payload) * 4).to_bytes(4, "little")
        payload = bytes(patched)
    requests: list[httpx.Request] = []
    stream = Chunks(payload)
    with pytest.raises(TtsCallError) as error:
        await client_for(
            stream, requests, status=status, headers=headers, media_type=media_type
        ).synthesize(REQUEST, POLICY, cancelled=lambda: False)
    expected = TtsFailure.OUTPUT_TRUNCATED if change == "truncated" else TtsFailure.RESPONSE_INVALID
    assert error.value.code == expected
    assert error.value.request_may_have_run and len(requests) == 1
    assert "untrusted" not in str(error.value) and "synthetic" not in str(error.value)


@pytest.mark.parametrize("change", ["odd_pcm", "empty_pcm", "over_budget", "too_long"])
async def test_pcm_shape_and_budget_violations_are_rejected(change: str) -> None:
    policy = replace(POLICY, engine_format=TtsEngineFormat.PCM)
    payload = b"\x00\x00" * 100
    if change == "odd_pcm":
        payload = b"\x00\x00\x00"
        expected = TtsFailure.RESPONSE_INVALID
    elif change == "empty_pcm":
        payload = b""
        expected = TtsFailure.RESPONSE_INVALID
    elif change == "over_budget":
        policy = replace(policy, max_pcm_bytes=1024)
        payload = b"\x00\x00" * 1024
        expected = TtsFailure.OUTPUT_LIMIT_EXCEEDED
    else:
        policy = replace(policy, max_audio_ms=100)
        payload = b"\x00\x00" * 24000
        expected = TtsFailure.OUTPUT_LIMIT_EXCEEDED
    with pytest.raises(TtsCallError) as error:
        await client_for(Chunks(payload), [], media_type="audio/pcm").synthesize(
            REQUEST, policy, cancelled=lambda: False
        )
    assert error.value.code == expected and error.value.request_may_have_run


async def test_total_response_bytes_are_capped_before_structural_parsing() -> None:
    policy = replace(POLICY, max_pcm_bytes=1024)
    payload = riff(fmt_chunk(), (b"data", b"\x00\x00" * 60000))
    with pytest.raises(TtsCallError) as error:
        await client_for(Chunks(payload), []).synthesize(REQUEST, policy, cancelled=lambda: False)
    assert error.value.code == TtsFailure.OUTPUT_LIMIT_EXCEEDED
    assert error.value.request_may_have_run and error.value.audio_bytes is not None


async def test_cancel_before_send_makes_no_request() -> None:
    requests: list[httpx.Request] = []
    with pytest.raises(TtsCallError) as error:
        await client_for(Chunks(b""), requests).synthesize(REQUEST, POLICY, cancelled=lambda: True)
    assert error.value.code == TtsFailure.CANCELLED
    assert not error.value.request_may_have_run and not requests


async def test_inflight_cancel_closes_transport_but_preserves_possible_engine_execution() -> None:
    stream = WaitingStream()
    cancel = asyncio.Event()
    task = asyncio.create_task(
        client_for(stream, []).synthesize(REQUEST, POLICY, cancelled=cancel.is_set)
    )
    await asyncio.wait_for(stream.started.wait(), timeout=2)
    cancel.set()
    with pytest.raises(TtsCallError) as error:
        await asyncio.wait_for(task, timeout=2)
    assert error.value.code == TtsFailure.CANCELLED
    assert error.value.request_may_have_run and stream.closed


async def test_absolute_deadline_interrupts_a_body_that_never_finishes() -> None:
    stream = WaitingStream()
    with pytest.raises(TtsCallError) as error:
        await asyncio.wait_for(
            client_for(stream, []).synthesize(
                REQUEST, replace(POLICY, timeout_seconds=0.05), cancelled=lambda: False
            ),
            timeout=2,
        )
    assert error.value.code == TtsFailure.DEADLINE_EXCEEDED
    assert error.value.request_may_have_run and stream.closed


async def test_transport_failure_after_send_is_unknown_not_success_or_stop() -> None:
    def handle(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("synthetic transport failure")

    with pytest.raises(TtsCallError) as error:
        await VllmTtsSynthesizer(ENDPOINT, transport=httpx.MockTransport(handle)).synthesize(
            REQUEST, POLICY, cancelled=lambda: False
        )
    assert error.value.code == TtsFailure.TRANSPORT_UNKNOWN
    assert error.value.request_may_have_run


@pytest.mark.parametrize(
    "address,port,model,binding",
    [
        ("8.8.8.8", 8000, "synthetic-tts", "binding-1"),
        ("127.0.0.1", 0, "synthetic-tts", "binding-1"),
        ("127.0.0.1", 8000, "bad model", "binding-1"),
        ("127.0.0.1", 8000, "synthetic-tts", ""),
    ],
)
def test_endpoint_identity_cannot_be_caller_supplied(
    address: str, port: int, model: str, binding: str
) -> None:
    with pytest.raises(ValueError):
        VllmTtsEndpoint(address, port, model, binding)


def test_bearer_token_is_accepted_but_never_exposed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A deployment that dials a private address must declare it; the default
    # allowlist is the loopback hop (see test_render_gateway_endpoint.py).
    monkeypatch.setenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", "10.1.2.3")
    endpoint = VllmTtsEndpoint("10.1.2.3", 8443, "synthetic-tts", "binding-1", "secret-token")
    assert endpoint.base_url == "http://10.1.2.3:8443"
    assert "secret-token" not in repr(endpoint)
    with pytest.raises(ValueError):
        VllmTtsEndpoint("10.1.2.3", 8443, "synthetic-tts", "binding-1", "bad token")
