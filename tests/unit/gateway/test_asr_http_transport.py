"""Actual TCP proves fixed routing, multipart transfer and environment proxy isolation."""

import asyncio
from contextlib import suppress

import pytest

from speechnexus_gateway.domain.asr import AsrCallError, AsrFailure, AsrPolicy
from speechnexus_gateway.infrastructure.vllm_asr import VllmAsrEndpoint, VllmAsrRecognizer
from tests.unit.gateway.test_vllm_asr import AUDIO, response_bytes


@pytest.mark.parametrize("redirect", [False, True])
async def test_real_tcp_uses_only_the_configured_endpoint_and_never_redirects(
    monkeypatch: pytest.MonkeyPatch, redirect: bool
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    requests: list[tuple[bytes, bytes]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            values = dict(
                line.lower().split(b":", 1) for line in headers.split(b"\r\n")[1:] if b":" in line
            )
            length = int(values[b"content-length"].strip())
            body = await reader.readexactly(length)
            requests.append((headers, body))
            content = response_bytes()
            status = b"307 Temporary Redirect" if redirect else b"200 OK"
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nContent-Type: text/event-stream\r\nX-Request-ID: request-1\r\n"
                + b"Location: /another-engine\r\n"
                + f"Content-Length: {len(content)}\r\nConnection: close\r\n\r\n".encode()
                + content
            )
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = VllmAsrRecognizer(VllmAsrEndpoint("127.0.0.1", port, "synthetic-asr", "binding-1"))
        if redirect:
            with pytest.raises(AsrCallError):
                await client.transcribe(
                    AUDIO, AsrPolicy("config-1", language="en"), cancelled=lambda: False
                )
        else:
            result = await client.transcribe(
                AUDIO, AsrPolicy("config-1", language="en"), cancelled=lambda: False
            )
            assert result.text == "合成 synthetic."
        assert len(requests) == 1
        headers, body = requests[0]
        assert headers.startswith(b"POST /v1/audio/transcriptions HTTP/1.1\r\n")
        assert b'name="language"\r\n\r\nen' in body and b"RIFF" in body


@pytest.mark.parametrize("complete", [True, False])
async def test_segment_preview_unblocks_the_native_terminal(complete: bool) -> None:
    prefix, tail = response_bytes().split(b"\n\n", 1)
    prefix += b"\n\n"
    if not complete:
        tail = tail.removesuffix(b"data: [DONE]\n\n")
    preview_received = asyncio.Event()
    response_closed = asyncio.Event()
    previews: list[str] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"X-Request-ID: request-1\r\nConnection: close\r\n"
                + f"Content-Length: {len(prefix) + len(tail)}\r\n\r\n".encode()
                + prefix
            )
            await writer.drain()
            await preview_received.wait()
            writer.write(tail)
            await writer.drain()
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            response_closed.set()

    async def on_preview(text: str) -> None:
        previews.append(text)
        preview_received.set()

    async with await asyncio.start_server(handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = VllmAsrRecognizer(VllmAsrEndpoint("127.0.0.1", port, "synthetic-asr", "binding-1"))
        transcription = client.transcribe_segment(
            AUDIO,
            AsrPolicy("config-1", timeout_seconds=3),
            cancelled=lambda: False,
            on_preview=on_preview,
        )
        try:
            if complete:
                result = await transcription
                assert result.text == "合成 synthetic."
            else:
                with pytest.raises(AsrCallError) as failure:
                    await transcription
                assert failure.value.code == AsrFailure.RESPONSE_INVALID
                assert failure.value.request_may_have_run
            assert previews == ["合成 synthetic."]
        finally:
            preview_received.set()
            await asyncio.wait_for(response_closed.wait(), timeout=3)
