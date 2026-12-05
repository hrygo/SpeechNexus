"""Bounded realtime-to-native PCM conversion and guarded, correlated SSE over real TCP."""

import asyncio
import hashlib
import io
import wave
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from struct import pack

import httpx
import pytest

from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrSegment
from speechnexus_gateway.application.realtime_asr_segments import realtime_asr_request_id
from speechnexus_gateway.domain.asr import (
    AsrCallError,
    AsrFailure,
    AsrPolicy,
    RealtimeAsrExecutionTarget,
)
from speechnexus_gateway.domain.canonical import JsonValue
from speechnexus_gateway.domain.realtime_stream import ASR_REALTIME_POOL_ID
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError, SubmitRequest
from speechnexus_gateway.infrastructure.realtime_asr_native import RealtimeAsrNative
from speechnexus_gateway.infrastructure.vllm_asr import VllmAsrEndpoint, VllmAsrRecognizer
from tests.unit.gateway.test_submit_execution import identity_for
from tests.unit.gateway.test_vllm_asr import Chunks, response_bytes

_TARGET = RealtimeAsrExecutionTarget(
    "node-1", "gateway-1", ASR_REALTIME_POOL_ID, "instance-1", 3, "binding-rev-1"
)
_NATIVE_ID = realtime_asr_request_id("intent-1", 0)
_PCM_SAMPLE = pack("<h", -2470)


def _request(**parameter_changes: JsonValue) -> SubmitRequest:
    command: JsonValue = {
        "schema_version": "1.0.0",
        "kind": "asr",
        "task_kind": "asr_realtime",
        "stage_role": "asr_review",
        "resources": {
            "voice": None,
            "voice_kind": None,
            "voice_material": None,
            "vocabulary": [],
            "vocabulary_source": None,
            "pronunciation": [],
            "pronunciation_source": None,
        },
        "audio": {"stream_id": "stream-1", "stream_epoch": 1},
        "parameters": {
            "language": "zh",
            "turn_detection": {"mode": "manual", "silence_duration_ms": 300},
            "finalization": "full_segment",
            "preview_interval_ms": 500,
            "max_segment_ms": 1000,
            "rollback_tokens": 0,
            "final_deadline_ms": 3000,
            "auxiliary_deadline_ms": 3000,
            "alignment": "off",
            "diarization": "off",
            "vocabulary_set_revision": None,
            "prompt": None,
            "temperature": 0,
            "response_format": "json",
            "timestamp_granularities": [],
            **parameter_changes,
        },
    }
    return SubmitRequest(identity_for(command, pool_id=_TARGET.pool_id), command)


def _native(
    port: int = 8080, *, transport: httpx.AsyncBaseTransport | None = None
) -> RealtimeAsrNative:
    return RealtimeAsrNative(
        VllmAsrRecognizer(
            VllmAsrEndpoint(
                "127.0.0.1",
                port,
                "synthetic-asr",
                _TARGET.binding_revision_id,
                bearer_token="0" * 64,
                execution_target=_TARGET,
            ),
            transport=transport,
        )
    )


@pytest.mark.parametrize(
    ("rate", "source_samples", "native_samples"), [(24000, 1, 1), (48000, 4, 2)]
)
async def test_filter_covers_even_short_or_partial_last_source_intervals(
    rate: int, source_samples: int, native_samples: int
) -> None:
    segment = RealtimeAsrSegment(3, 19, 19 + source_samples, rate, _PCM_SAMPLE * source_samples)
    prepared = await _native().prepare(_request(), segment)

    assert prepared.sample_count == native_samples
    assert prepared.pcm16 == _PCM_SAMPLE * native_samples
    assert prepared.pcm_digest == "sha256:" + hashlib.sha256(prepared.pcm16).hexdigest()


async def test_16khz_is_byte_exact_and_mismatched_or_excess_pcm_is_refused() -> None:
    native = _native()
    request = _request()
    pcm = pack("<hhh", -32768, 32767, 250)
    segment = RealtimeAsrSegment(0, 5, 8, 16_000, pcm)
    assert (await native.prepare(request, segment)).pcm16 is pcm

    with pytest.raises(InvalidExecutionRequestError):
        await native.prepare(request, replace(segment, end_sample=9))
    with pytest.raises(InvalidExecutionRequestError):
        await native.prepare(
            request, replace(segment, start_sample=0, end_sample=16_001, pcm=b"\x00\x00" * 16_001)
        )
    with pytest.raises(InvalidExecutionRequestError):
        native.validate_request(
            replace(request, identity=replace(request.identity, instance_generation=4))
        )


def test_preflight_refuses_noncanonical_generation_parameters() -> None:
    native = _native()
    with pytest.raises(InvalidExecutionRequestError):
        native.validate_request(_request(prompt=""))
    with pytest.raises(InvalidExecutionRequestError):
        native.validate_request(_request(temperature=0.25))


@pytest.mark.parametrize("terminal", ["complete", "missing", "foreign-id"])
async def test_native_tcp_send_uses_guard_and_verified_sse_terminal(terminal: str) -> None:
    ready = asyncio.Event()
    response_closed = asyncio.Event()
    requests: list[tuple[bytes, bytes, bool]] = []
    previews: list[tuple[str, bool]] = []
    guard_active = False
    prefix, tail = response_bytes().replace(b"request-1", _NATIVE_ID.encode()).split(b"\n\n", 1)
    prefix += b"\n\n"
    if terminal == "missing":
        tail = tail.removesuffix(b"data: [DONE]\n\n")
    elif terminal == "foreign-id":
        tail = tail.replace(_NATIVE_ID.encode(), b"unrelated-request", 1)

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            requests.append((headers, await reader.readexactly(length), guard_active))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
                + f"X-Request-ID: {_NATIVE_ID}\r\n".encode()
                + f"Content-Length: {len(prefix) + len(tail)}\r\n\r\n".encode()
                + prefix
            )
            await writer.drain()
            await ready.wait()
            writer.write(tail)
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            response_closed.set()

    @asynccontextmanager
    async def send_guard() -> AsyncIterator[None]:
        nonlocal guard_active
        guard_active = True
        try:
            yield
        finally:
            guard_active = False

    async def on_preview(text: str) -> None:
        previews.append((text, guard_active))
        ready.set()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        native = _native(server.sockets[0].getsockname()[1])
        request = _request()
        native.validate_request(request)
        prepared = await native.prepare(
            request, RealtimeAsrSegment(0, 71, 2472, 24_000, _PCM_SAMPLE * 2401)
        )
        assert not requests
        assert prepared.policy == AsrPolicy("policy-rev-1", language="zh", timeout_seconds=3)
        assert prepared.sample_count == 1601
        transcription = native.transcribe_prepared(
            prepared,
            native_request_id=_NATIVE_ID,
            send_guard=send_guard,
            on_preview=on_preview,
            cancelled=lambda: False,
            remaining_timeout_s=2,
        )
        try:
            if terminal == "complete":
                result = await transcription
                assert result.text == "合成 synthetic."
                assert result.engine_request_id == "transcribe-" + _NATIVE_ID
                assert result.completion_tokens == 7
                assert result.policy_digest == prepared.policy.digest
            else:
                with pytest.raises(AsrCallError) as error:
                    await transcription
                assert error.value.code == AsrFailure.RESPONSE_INVALID
                assert error.value.request_may_have_run
            assert previews == [("合成 synthetic.", False)]
            [(headers, body, covered_by_guard)] = requests
            assert covered_by_guard
            assert headers.startswith(b"POST /v1/audio/transcriptions HTTP/1.1\r\n")
            assert b"x-request-id: " + _NATIVE_ID.encode() + b"\r\n" in headers.lower()
            assert b'name="language"\r\n\r\nzh\r\n' in body
            assert b'name="model"\r\n\r\n' + prepared.served_model.encode() + b"\r\n" in body
            assert b'name="max_completion_tokens"\r\n\r\n1024\r\n' in body
            with wave.open(io.BytesIO(body[body.index(b"RIFF") :]), "rb") as audio:
                assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) == (
                    16000,
                    1,
                    2,
                )
                assert audio.getnframes() == prepared.sample_count
                assert audio.readframes(audio.getnframes()) == prepared.pcm16
        finally:
            ready.set()
            if requests:
                await asyncio.wait_for(response_closed.wait(), timeout=2)


@pytest.mark.parametrize("refusal_at", ["enter", "exit"])
async def test_guard_refusal_prevents_send_or_closes_open_response(refusal_at: str) -> None:
    requests: list[httpx.Request] = []
    previews: list[str] = []
    stream = Chunks(response_bytes().replace(b"request-1", _NATIVE_ID.encode()))

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream", "x-request-id": _NATIVE_ID},
            stream=stream,
        )

    @asynccontextmanager
    async def send_guard() -> AsyncIterator[None]:
        if refusal_at == "enter":
            raise InvalidExecutionRequestError("send refused")
        yield
        raise InvalidExecutionRequestError("send guard settlement refused")

    async def on_preview(text: str) -> None:
        previews.append(text)

    native = _native(transport=httpx.MockTransport(handle))
    prepared = await native.prepare(_request(), RealtimeAsrSegment(0, 0, 1, 16_000, _PCM_SAMPLE))
    with pytest.raises(InvalidExecutionRequestError):
        await native.transcribe_prepared(
            prepared,
            native_request_id=_NATIVE_ID,
            send_guard=send_guard,
            on_preview=on_preview,
            cancelled=lambda: False,
            remaining_timeout_s=2,
        )

    assert len(requests) == (1 if refusal_at == "exit" else 0)
    assert stream.closed == (refusal_at == "exit")
    assert not previews
