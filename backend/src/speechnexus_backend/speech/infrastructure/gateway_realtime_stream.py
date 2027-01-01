"""Transport for the original realtime execution on the admitted Gateway."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import struct
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal, NamedTuple, Protocol

from pydantic import SecretStr
from speechnexus_contracts.execution_models import SubmitExecutionRequest, SubmitExecutionResponse
from speechnexus_contracts.execution_stream import parse
from speechnexus_contracts.execution_stream_models import (
    ExecutionStreamControlEvent,
    StreamOpen,
    StreamOpened,
)
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosedOK, WebSocketException

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.realtime_public_stream import (
    RealtimeExecutionLanes,
    RealtimeOutputPcm,
    RealtimePublicStreamError,
)
from speechnexus_backend.speech.domain.gateway_origin import gateway_origin
from speechnexus_backend.speech.domain.realtime_sessions import (
    REALTIME_DUPLEX_TASK_KIND,
    CancelMode,
    RealtimeStageRole,
    RealtimeStreamHandoff,
    SessionUnavailableError,
)
from speechnexus_backend.speech.domain.runtime_intents import identifier
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionError,
    _json_object,
)
from speechnexus_backend.speech.infrastructure.realtime_submit import build_realtime_submit_requests

_STREAM_PATH = "/internal/v1/executions/realtime/stream"
# contracts/internal/execution-stream.schema.json: x-speechnexus-binary-frame
_PCM_HEADER = struct.Struct(">4sBBHIIQII")
_PCM_SAMPLE_BYTES = 2
_ASR_EVENT_TYPES = frozenset(
    {
        "stream.input.ack",
        "stream.heartbeat",
        "stream.asr.preview",
        "stream.asr.final",
        "stream.asr.failed",
        "stream.error",
    }
)
_TTS_EVENT_TYPES = frozenset({"stream.text.ack", "stream.heartbeat", "stream.error"})
_WIRE_LOGGER = logging.Logger(__name__)
_WIRE_LOGGER.disabled = True  # websockets frame logging includes authentication and content.


class GatewayRealtimeStreamError(RealtimePublicStreamError):
    """Transport or protocol failure with a safe, fixed message."""


class RealtimeExecutionPreparer(Protocol):
    async def prepare_realtime(
        self, request: SubmitExecutionRequest
    ) -> SubmitExecutionResponse: ...


class _Opening(NamedTuple):
    event: StreamOpen
    max_chunk_samples: int
    wire_text: str


class _DirectConnect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # The component credential is scoped to this exact management endpoint.
        return exc


def _envelope(kind: str, seq: int) -> dict[str, Any]:
    return {
        "schema_version": "1.1.0",
        "type": kind,
        "seq": seq,
        "sent_at": datetime.now(UTC).isoformat(),
    }


def _opening(handoff: RealtimeStreamHandoff, request: SubmitExecutionRequest) -> _Opening:
    tts = request["command"]["stage_role"] == "tts_talker"
    try:
        command = json.loads(handoff.command_document)
        if command["task_kind"] == REALTIME_DUPLEX_TASK_KIND:
            command = command["components"]["tts" if tts else "asr"]
        limits = json.loads(handoff.limits_document)
        max_chunk_ms = 0 if tts else limits["max_input_chunk_ms"]
        if not tts and (type(max_chunk_ms) is not int or max_chunk_ms <= 0):
            raise ValueError
        event = parse(
            "ExecutionStreamControlEvent",
            {
                **_envelope("stream.open", 0),
                "operation_id": request["operation_id"],
                "attempt_id": request["attempt_id"],
                "submit_intent_id": request["submit_intent_id"],
                "fencing_token": request["fencing_token"],
                "stream_id": handoff.connection_id,
                "stream_epoch": handoff.stream_epoch,
                "input": None if tts else command["input"],
                "output": command["output"] if tts else None,
                "max_message_bytes": limits["max_message_bytes"],
                "input_credit_samples": 0 if tts else limits["input_credit_samples"],
                "input_kind": "text" if tts else "pcm",
                "input_credit_codepoints": limits["input_credit_codepoints"] if tts else 0,
            },
        )
    except KeyError, TypeError, ValueError, RecursionError:
        raise SessionUnavailableError from None
    assert event["type"] == "stream.open"
    max_chunk_samples = 0
    if tts:
        if event.get("output") is None:
            raise SessionUnavailableError
    else:
        pcm = event["input"]
        if pcm is None or (max_chunk_samples := max_chunk_ms * pcm["sample_rate_hz"] // 1000) <= 0:
            raise SessionUnavailableError
    return _Opening(event, max_chunk_samples, _wire_text(event, event["max_message_bytes"]))


def _placement(request: SubmitExecutionRequest) -> tuple[str, str]:
    return request["gateway_id"], request["host_node_id"]


def _wire_text(event: Mapping[str, Any], max_bytes: int) -> str:
    text = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > max_bytes:
        raise GatewayRealtimeStreamError("Gateway stream control exceeds the message limit")
    return text


async def _receive(
    socket: ClientConnection, opening: StreamOpen, max_bytes: int
) -> ExecutionStreamControlEvent:
    try:
        message = await socket.recv()
    except OSError, WebSocketException:
        raise GatewayRealtimeStreamError("Gateway stream connection ended") from None
    return _control_event(message, opening, max_bytes)


def _control_event(
    message: str | bytes, opening: StreamOpen, max_bytes: int
) -> ExecutionStreamControlEvent:
    try:
        if not isinstance(message, str) or len(message) > max_bytes:
            raise ValueError
        data = message.encode("utf-8")
        if len(data) > max_bytes:
            raise ValueError
        event = parse("ExecutionStreamControlEvent", _json_object(data))
    except ValueError, RecursionError:
        raise GatewayRealtimeStreamError("Invalid Gateway stream control") from None
    if (
        event.get("operation_id") != opening["operation_id"]
        or event["stream_id"] != opening["stream_id"]
        or event["stream_epoch"] != opening["stream_epoch"]
        or ("attempt_id" in event and event["attempt_id"] != opening["attempt_id"])
    ):
        raise GatewayRealtimeStreamError("Gateway stream control has a different identity")
    return event


def _require_opened(event: ExecutionStreamControlEvent, opening: StreamOpen) -> StreamOpened:
    if (
        event["type"] != "stream.opened"
        or event["submit_intent_id"] != opening["submit_intent_id"]
        or event["fencing_token"] != opening["fencing_token"]
        or event["input_kind"] != opening["input_kind"]
        or event["input_credit_codepoints"] > opening["input_credit_codepoints"]
        or (opening["input_kind"] == "pcm" and event["output_credit_samples"] != 0)
        or event["input_credit_samples"] > opening["input_credit_samples"]
        or event["max_message_bytes"] > opening["max_message_bytes"]
    ):
        raise GatewayRealtimeStreamError("Gateway stream opening was not confirmed")
    return event


class GatewayRealtimeStream:
    """A validated, authenticated stream owned by its opening context."""

    def __init__(
        self,
        socket: ClientConnection,
        opening: StreamOpen,
        opened: StreamOpened,
        max_chunk_samples: int,
        timeout_seconds: float,
    ) -> None:
        self._socket = socket
        self._opening = opening
        self._opened = opened
        self._max_bytes = opened["max_message_bytes"]
        self._max_pcm_chunk_bytes = (
            min(max_chunk_samples, (self._max_bytes - _PCM_HEADER.size) // _PCM_SAMPLE_BYTES)
            * _PCM_SAMPLE_BYTES
        )
        self._timeout = timeout_seconds
        self._send_lock = asyncio.Lock()
        self._input_seq = opening["seq"]
        self._output_seq = opened["seq"]
        self._output_pcm_seq = 0
        self._output_pcm_end = 0
        self._output_credit = opened["output_credit_samples"]
        self._closing: CancelMode | None = None

    @property
    def opened(self) -> StreamOpened:
        return self._opened.copy()

    @property
    def max_pcm_chunk_bytes(self) -> int:
        return self._max_pcm_chunk_bytes

    async def send_pcm(self, pcm: bytes, *, start_sample: int, chunk_seq: int) -> None:
        """Frame and send one PCM chunk within the admitted and negotiated bounds."""
        length = len(pcm)
        if not 0 < length <= self._max_pcm_chunk_bytes or length % _PCM_SAMPLE_BYTES:
            raise GatewayRealtimeStreamError("Gateway PCM frame is outside the message bounds")
        try:
            header = _PCM_HEADER.pack(
                b"SNX1",
                1,  # version
                1,  # input PCM
                0,  # flags
                self._opening["stream_epoch"],
                chunk_seq,
                start_sample,
                length // _PCM_SAMPLE_BYTES,
                length,
            )
        except struct.error:
            raise GatewayRealtimeStreamError("Invalid Gateway PCM frame coordinates") from None
        async with self._send_lock:
            self._require_writable()
            await self._send(header + pcm)

    async def commit(self, segment_seq: int, start_sample: int, end_sample: int) -> None:
        await self._control(
            "stream.asr.commit",
            segment_seq=segment_seq,
            sample_span={"start": start_sample, "end": end_sample},
        )

    async def reset_preview(self, segment_seq: int, through_sample: int) -> None:
        await self._control(
            "stream.asr.preview.reset", segment_seq=segment_seq, through_sample=through_sample
        )

    async def close(self, mode: CancelMode) -> None:
        """Send one close request. Durable cancellation and stop evidence are separate."""
        await self._control("stream.close", mode=mode, reason="client_close")

    async def append_text(self, seq: int, offset: int, text: str) -> None:
        await self._control("stream.text.append", text_seq=seq, offset_codepoints=offset, text=text)

    async def commit_text(self, seq: int, through: int) -> None:
        await self._control("stream.text.commit", text_seq=seq, through_codepoint=through)

    async def finish_text(self, seq: int, through: int) -> None:
        await self._control("stream.text.finish", text_seq=seq, final_codepoint=through)

    async def acknowledge_output(self, consumed: int, credit: int) -> None:
        if consumed != self._output_pcm_end or credit < max(consumed, self._output_credit):
            raise GatewayRealtimeStreamError("Invalid Gateway PCM output credit")
        await self._control(
            "stream.output.ack", consumed_through_sample=consumed, credit_samples=credit
        )
        self._output_credit = credit

    async def receive_tts(self) -> ExecutionStreamControlEvent | RealtimeOutputPcm | None:
        try:
            message = await self._socket.recv()
        except ConnectionClosedOK as exc:
            if exc.rcvd is not None and exc.rcvd.code == 1000:
                return None
            raise GatewayRealtimeStreamError("Gateway TTS stream did not finish") from None
        except OSError, WebSocketException:
            raise GatewayRealtimeStreamError("Gateway TTS stream connection ended") from None
        if isinstance(message, bytes):
            return self._output_pcm(message)
        return self._ordered_control(
            _control_event(message, self._opening, self._max_bytes), _TTS_EVENT_TYPES
        )

    def _output_pcm(self, frame: bytes) -> RealtimeOutputPcm:
        if not _PCM_HEADER.size < len(frame) <= self._max_bytes:
            raise GatewayRealtimeStreamError("Gateway PCM output exceeds the message bounds")
        magic, version, kind, flags, epoch, seq, start, samples, length = _PCM_HEADER.unpack_from(
            frame
        )
        pcm = frame[_PCM_HEADER.size :]
        if (
            (magic, version, kind, flags) != (b"SNX1", 1, 2, 0)
            or epoch != self._opening["stream_epoch"]
            or seq != self._output_pcm_seq
            or start != self._output_pcm_end
            or length != len(pcm)
            or samples * _PCM_SAMPLE_BYTES != length
            or start + samples > self._output_credit
        ):
            raise GatewayRealtimeStreamError("Gateway PCM output does not match its stream")
        self._output_pcm_seq += 1
        self._output_pcm_end += samples
        return RealtimeOutputPcm(start, pcm)

    async def receive(self) -> ExecutionStreamControlEvent:
        """Read the next control event from the sole receiving task."""
        event = await _receive(self._socket, self._opening, self._max_bytes)
        return self._ordered_control(event, _ASR_EVENT_TYPES)

    def _ordered_control(
        self, event: ExecutionStreamControlEvent, allowed: frozenset[str]
    ) -> ExecutionStreamControlEvent:
        if event["type"] not in allowed or event["seq"] <= self._output_seq:
            raise GatewayRealtimeStreamError("Unexpected Gateway stream control sequence")
        self._output_seq = event["seq"]
        return event

    def _require_writable(self) -> None:
        if self._closing:
            raise GatewayRealtimeStreamError("Gateway stream is closing")

    async def _control(
        self,
        kind: Literal[
            "stream.asr.commit",
            "stream.asr.preview.reset",
            "stream.close",
            "stream.text.append",
            "stream.text.commit",
            "stream.text.finish",
            "stream.output.ack",
        ],
        **fields: Any,
    ) -> None:
        async with self._send_lock:
            if kind != "stream.output.ack" or self._closing != "drain":
                self._require_writable()
            seq = self._input_seq + 1
            try:
                event = parse(
                    "ExecutionStreamControlEvent",
                    {
                        **_envelope(kind, seq),
                        "operation_id": self._opening["operation_id"],
                        "attempt_id": self._opening["attempt_id"],
                        "stream_id": self._opening["stream_id"],
                        "stream_epoch": self._opening["stream_epoch"],
                        **fields,
                    },
                )
            except ValueError:
                raise GatewayRealtimeStreamError("Invalid Gateway stream send control") from None
            message = _wire_text(event, self._max_bytes)
            if kind == "stream.close":
                self._closing = fields["mode"]
            self._input_seq = seq
            await self._send(message)

    async def _send(self, message: bytes | str) -> None:
        try:
            async with asyncio.timeout(self._timeout):
                await self._socket.send(message)
        except asyncio.CancelledError:
            self._closing = "abort"
            raise
        except OSError, WebSocketException:
            self._closing = "abort"
            raise GatewayRealtimeStreamError("Gateway stream send failed") from None


class GatewayRealtimeStreamClient:
    def __init__(
        self,
        gateway: RealtimeExecutionPreparer,
        *,
        base_url: str,
        credential: SecretStr,
        timeout_seconds: float,
        ssl_context: ssl.SSLContext | None = None,
        gateway_id: str | None = None,
        host_node_id: str | None = None,
        peer_clients: tuple[GatewayRealtimeStreamClient, ...] = (),
    ) -> None:
        _, origin = gateway_origin(base_url, label="Realtime Gateway")
        if origin.scheme != "https":
            raise ValueError("Realtime Gateway requires an HTTPS origin")
        if not credential.get_secret_value():
            raise ValueError("Realtime Gateway requires a component credential")
        if not 0 < timeout_seconds <= 600:
            raise ValueError("Realtime Gateway requires a bounded transport timeout")
        if (gateway_id is None) != (host_node_id is None):
            raise ValueError("Realtime Gateway scope requires both gateway and host identities")
        if gateway_id is not None and host_node_id is not None:
            identifier(gateway_id)
            identifier(host_node_id)
        context = ssl.create_default_context() if ssl_context is None else ssl_context
        if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("Realtime Gateway requires a verified TLS peer")
        self._gateway = gateway
        self._uri = f"wss://{origin.netloc}{_STREAM_PATH}"
        self._credential = credential
        self._timeout = timeout_seconds
        self._ssl = context
        self._scope = (
            (gateway_id, host_node_id)
            if gateway_id is not None and host_node_id is not None
            else None
        )
        self._peers: dict[tuple[str, str], GatewayRealtimeStreamClient] = {}
        for peer in peer_clients:
            scope = peer._scope
            if self._scope is None or scope is None or scope == self._scope or scope in self._peers:
                raise ValueError("Realtime Gateway peers require distinct scopes")
            self._peers[scope] = peer

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        gateway: RealtimeExecutionPreparer,
        ssl_context: ssl.SSLContext | None = None,
        gateway_id: str | None = None,
        host_node_id: str | None = None,
        peer_clients: tuple[GatewayRealtimeStreamClient, ...] = (),
    ) -> GatewayRealtimeStreamClient:
        base_url = settings.execution_gateway_base_url
        credential = settings.execution_gateway_component_credential
        if base_url is None or credential is None:
            raise ValueError("Realtime Gateway origin and component credential are required")
        return cls(
            gateway,
            base_url=str(base_url),
            credential=credential,
            timeout_seconds=settings.execution_gateway_timeout_seconds,
            ssl_context=ssl_context,
            gateway_id=gateway_id,
            host_node_id=host_node_id,
            peer_clients=peer_clients,
        )

    @asynccontextmanager
    async def open(self, handoff: RealtimeStreamHandoff) -> AsyncIterator[GatewayRealtimeStream]:
        """Prepare the exact admitted command and open its stream once."""
        if len(handoff.stages) != 1 or handoff.stages[0].stage_role not in (
            "asr_review",
            "tts_talker",
        ):
            raise SessionUnavailableError
        [request] = build_realtime_submit_requests(handoff)
        client = self._client_for(request)
        opening = _opening(handoff, request)
        await client._prepare(request)
        async with client._connect(opening) as stream:
            yield stream

    @asynccontextmanager
    async def open_duplex(
        self, handoff: RealtimeStreamHandoff
    ) -> AsyncIterator[tuple[GatewayRealtimeStream, GatewayRealtimeStream]]:
        """Open the original stages at their admitted Gateways, in ASR and TTS order."""
        requests = build_realtime_submit_requests(handoff)
        if tuple(request["command"]["stage_role"] for request in requests) != (
            "asr_review",
            "tts_talker",
        ):
            raise SessionUnavailableError
        async with self._open_placed_stages(handoff, requests) as (asr, tts):
            yield asr, tts

    @asynccontextmanager
    async def open_with_asr_preview(
        self, handoff: RealtimeStreamHandoff, *, duplex: bool
    ) -> AsyncIterator[RealtimeExecutionLanes]:
        """Open the complete originally admitted ASR recipe, including its review authority."""
        roles: tuple[RealtimeStageRole, ...] = (
            ("asr_preview", "asr_review", "tts_talker") if duplex else ("asr_preview", "asr_review")
        )
        submits = build_realtime_submit_requests(handoff)
        by_role = {request["command"]["stage_role"]: request for request in submits}
        if len(submits) != len(roles) or by_role.keys() != set(roles):
            raise SessionUnavailableError
        requests = tuple(by_role[role] for role in roles)
        async with self._open_placed_stages(handoff, requests) as streams:
            preview, review, *other = streams
            yield RealtimeExecutionLanes(
                review, tts=other[0] if other else None, asr_preview=preview
            )

    @asynccontextmanager
    async def _open_placed_stages(
        self, handoff: RealtimeStreamHandoff, requests: tuple[SubmitExecutionRequest, ...]
    ) -> AsyncIterator[tuple[GatewayRealtimeStream, ...]]:
        if (
            self._scope is None
            or len({request["stage_id"] for request in requests}) != len(requests)
            or len({request["submit_intent_id"] for request in requests}) != len(requests)
        ):
            raise SessionUnavailableError
        stages = tuple(
            (self._client_for(request), request, _opening(handoff, request)) for request in requests
        )
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(self._timeout):
                for client, request, _ in stages:
                    await client._prepare(request)
                streams = [
                    await stack.enter_async_context(client._connect(opening))
                    for client, _, opening in stages
                ]
            yield tuple(streams)

    def _client_for(self, request: SubmitExecutionRequest) -> GatewayRealtimeStreamClient:
        placement = _placement(request)
        if self._scope is None or self._scope == placement:
            return self
        try:
            return self._peers[placement]
        except KeyError:
            raise SessionUnavailableError from None

    async def _prepare(self, request: SubmitExecutionRequest) -> None:
        try:
            receipt = await self._gateway.prepare_realtime(request)
        except GatewayExecutionError:
            raise GatewayRealtimeStreamError(
                "Gateway stream preparation was not confirmed"
            ) from None
        if receipt["execution_state"] != "submitting":
            raise GatewayRealtimeStreamError("Gateway execution cannot be opened")

    @asynccontextmanager
    async def _connect(self, planned: _Opening) -> AsyncIterator[GatewayRealtimeStream]:
        opening, max_chunk_samples, wire_open = planned
        max_bytes = opening["max_message_bytes"]
        connection = _DirectConnect(
            self._uri,
            additional_headers={"Authorization": f"Bearer {self._credential.get_secret_value()}"},
            ssl=self._ssl,
            proxy=None,
            compression=None,
            max_size=max_bytes,
            max_queue=4,
            open_timeout=self._timeout,
            close_timeout=self._timeout,
            logger=_WIRE_LOGGER,
        )
        try:
            socket = await connection
        except OSError, WebSocketException:
            raise GatewayRealtimeStreamError("Gateway stream handshake failed") from None
        try:
            try:
                async with asyncio.timeout(self._timeout):
                    await socket.send(wire_open)
                    event = await _receive(socket, opening, max_bytes)
            except OSError, WebSocketException:
                raise GatewayRealtimeStreamError("Gateway stream opening failed") from None
            yield GatewayRealtimeStream(
                socket, opening, _require_opened(event, opening), max_chunk_samples, self._timeout
            )
        finally:
            await socket.close()
