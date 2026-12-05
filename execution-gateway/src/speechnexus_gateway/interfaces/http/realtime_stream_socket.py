"""Shared wire envelope and control handshake for internal realtime streams."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from speechnexus_contracts.execution_stream import parse
from speechnexus_contracts.execution_stream_models import ExecutionStreamControlEvent, StreamOpen
from starlette.types import Message
from starlette.websockets import WebSocketState

from speechnexus_gateway.domain.realtime_stream import RealtimeStreamIdentity
from speechnexus_gateway.interfaces.realtime_stream_payloads import stream_open_identity
from speechnexus_gateway.private_deployment import nonfinite, unique_pairs

STREAM_PATH = "/internal/v1/executions/realtime/stream"
_MAX_OPEN_BYTES = 1_048_576
_OPEN_TIMEOUT_SECONDS = 5


def parse_control(message: Message, limit: int) -> ExecutionStreamControlEvent:
    text = message.get("text")
    if not isinstance(text, str) or len(text) > limit:
        raise ValueError("Expected bounded JSON control")
    if len(text.encode("utf-8")) > limit:
        raise ValueError("Expected bounded JSON control")
    return parse(
        "ExecutionStreamControlEvent",
        json.loads(text, object_pairs_hook=unique_pairs, parse_constant=nonfinite),
    )


async def read_open(socket: WebSocket) -> tuple[StreamOpen, RealtimeStreamIdentity]:
    async with asyncio.timeout(_OPEN_TIMEOUT_SECONDS):
        message = await socket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message["code"])
    event = parse_control(message, _MAX_OPEN_BYTES)
    if event["type"] != "stream.open":
        raise ValueError("Expected stream.open")
    return event, stream_open_identity(event)


class StreamEvents:
    def __init__(self, socket: WebSocket, opening: RealtimeStreamIdentity, limit: int) -> None:
        self._socket = socket
        self._opening = opening
        self.limit = limit
        self._next_seq = 0
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._draining = False

    def stop(self) -> None:
        self._closed = True

    def drain(self) -> None:
        self._draining = True

    @property
    def draining(self) -> bool:
        return self._draining

    @property
    def stopped(self) -> bool:
        return self._closed or self._draining

    async def send(self, kind: str, **fields: Any) -> None:
        async with self._send_lock:
            if self.stopped:
                raise TransportClosedError(drain=self._draining)
            await self._send_locked(kind, fields)

    def _require_pcm_open(self) -> None:
        if self.stopped or self._socket.client_state is WebSocketState.DISCONNECTED:
            raise WebSocketDisconnect

    async def send_pcm(self, message: bytes, *, authorize: Callable[[], Awaitable[None]]) -> None:
        async with self._send_lock:
            self._require_pcm_open()
            await authorize()
            self._require_pcm_open()
            await self._socket.send_bytes(message)

    async def send_asr_final(self, authorize: Callable[[], Awaitable[bool]], **fields: Any) -> None:
        async with self._send_lock:
            if self._closed:
                raise TransportClosedError
            draining = await authorize()
            # The close frame may arrive while the first read is returning.
            if self._draining and not draining:
                draining = await authorize()
            if self._closed or (self._draining and not draining):
                raise TransportClosedError(drain=self._draining)
            if draining:
                self.drain()
            await self._send_locked("stream.asr.final", fields)

    async def _send_locked(self, kind: str, fields: dict[str, Any]) -> None:
        if self._socket.client_state is WebSocketState.DISCONNECTED:
            raise WebSocketDisconnect
        event = parse(
            "ExecutionStreamControlEvent",
            {
                "schema_version": "1.1.0",
                "type": kind,
                "operation_id": self._opening.operation_id,
                "stream_id": self._opening.stream_id,
                "stream_epoch": self._opening.stream_epoch,
                "seq": self._next_seq,
                "sent_at": datetime.now(UTC).isoformat(),
                **fields,
            },
        )
        text = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(text.encode("utf-8")) > self.limit:
            raise ValueError("Execution stream event exceeds the negotiated message size")
        await self._socket.send_text(text)
        self._next_seq += 1

    async def error(self, code: str, message: str) -> None:
        await self.send(
            "stream.error", error={"code": code, "message": message, "retryable": False}
        )


class TransportClosedError(Exception):
    """Peer requested normal transport closure."""

    def __init__(self, *, drain: bool = False) -> None:
        self.drain = drain


class PrematureInputError(Exception):
    """Peer sent media or control before the processor was ready."""


async def deny(events: StreamEvents, socket: WebSocket, code: str, message: str) -> None:
    if socket.client_state is WebSocketState.CONNECTED:
        if not events.stopped:
            await events.error(code, message)
        await socket.close(code=1008)
