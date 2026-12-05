"""Public realtime WebSocket backed by the original admitted execution stream."""

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from speechnexus_contracts.execution_stream_models import (
    ExecutionStreamControlEvent,
    StreamAsrPreview,
    StreamTextAck,
)
from speechnexus_contracts.models import Operation
from speechnexus_contracts.realtime import parse as parse_session
from speechnexus_contracts.realtime_events import parse
from speechnexus_contracts.realtime_events_models import RealtimeEvent, SessionUpdate
from speechnexus_contracts.realtime_models import RealtimeTerminalOperation
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.websockets import WebSocketState

from speechnexus_backend.speech.application.realtime_public_stream import (
    RealtimeExecutionStream,
    RealtimeOutputPcm,
    RealtimePublicConnection,
    RealtimePublicStream,
    RealtimePublicStreamError,
    RealtimeTtsExecutionStream,
)
from speechnexus_backend.speech.application.realtime_sessions import RealtimeSessions
from speechnexus_backend.speech.domain.public_jobs import identifier
from speechnexus_backend.speech.domain.realtime_sessions import (
    CancelMode,
    RealtimeOperation,
    RealtimeSession,
    SessionConflictError,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionRejectedError,
    SessionUnavailableError,
    realtime_public_operation_id,
)
from speechnexus_backend.speech.interfaces.http.model_errors import model_error
from speechnexus_backend.speech.interfaces.http.origin_policy import rejected_authority
from speechnexus_backend.speech.interfaces.http.realtime_operation import (
    is_realtime_idempotency_key,
    operation_wire,
    terminal_operation_reference,
)
from speechnexus_backend.speech.interfaces.http.realtime_sessions import (
    _ERRORS as _SESSION_ERRORS,
)
from speechnexus_backend.speech.interfaces.http.realtime_sessions import (
    REALTIME_STREAM_PATH,
    _nonfinite,
    _object,
)
from speechnexus_backend.speech.interfaces.realtime_asr_input import (
    PCM_BYTES_PER_SAMPLE,
    RealtimeAsrInput,
    RealtimeAsrInputError,
    RealtimeAsrPublicSegment,
)
from speechnexus_backend.speech.interfaces.realtime_asr_preview import RealtimeAsrPreviewRelay

_DUPLEX_LOG = logging.getLogger("uvicorn.error.speechnexus.realtime_duplex")
_MAX_COMMAND_IDS = 65_536
_HANDSHAKE_SECONDS = 10
_STATUS_POLL_SECONDS = 0.5
_CLOSE_REPLY_WINDOW_SECONDS = 15
_MESSAGES = {
    "invalid_realtime_request": "Enter a valid realtime command.",
    "realtime_feature_disabled": "Realtime session admission is disabled.",
    "realtime_origin_rejected": "The request authority is not allowed.",
    "realtime_session_not_found": "The session was not found.",
    "realtime_session_conflict": "The original session cannot open another stream.",
    "realtime_session_unavailable": "The original realtime execution is unavailable.",
    "unsupported_parameter": "The realtime command is unsupported for this session.",
    "idempotency_conflict": "The event ID belongs to a different command.",
    "realtime_capacity": "The session reached its command limit.",
    "realtime_backpressure": "Wait for the current input to finish.",
    "tts_stage_cancel_requested": "Cancellation of the original TTS stage has been accepted.",
    "tts_cancellation_outcome_unknown": "The original TTS cancellation outcome is unknown.",
    "realtime_chunk_limit": "The audio chunk exceeds the input limit.",
    "invalid_audio": "Send a nonempty PCM16 audio chunk in canonical base64.",
    "empty_audio_buffer": "Append audio before committing the buffer.",
}


def _error(code: str, *, unavailable: bool = False) -> dict[str, Any]:
    message = _MESSAGES[code] if code in _MESSAGES else _SESSION_ERRORS[code][1]
    return {
        "error": {
            "code": code,
            "type": "service_unavailable_error" if unavailable else "invalid_request_error",
            "message": message,
            "param": None,
            "request_id": "req-" + uuid4().hex,
            "retryable": False,
        }
    }


def _error_event(code: str, *, unavailable: bool = False) -> dict[str, Any]:
    event = {
        "type": "error",
        "event_id": "event-" + uuid4().hex,
        **_error(code, unavailable=unavailable),
    }
    parse("RealtimeEvent", event)
    return event


async def _deny(socket: WebSocket, status: int, code: str) -> None:
    if "websocket.http.response" in socket.scope.get("extensions", {}):
        response = (
            model_error("model_not_found", "req-" + uuid4().hex)
            if code == "model_not_found"
            else JSONResponse(_error(code, unavailable=status == 503), status_code=status)
        )
        await socket.send_denial_response(response)
    else:
        await socket.close(1008, reason=code)


@dataclass(frozen=True, slots=True)
class _PublicSegment:
    item_id: str
    previous_item_id: str | None
    segment_id: str
    start: int
    end: int

    @property
    def span(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end}


@dataclass(slots=True)
class _PublicOutput:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    seq: int = 0


class _RealtimeSocket:
    def __init__(
        self,
        socket: WebSocket,
        service: RealtimePublicStream,
        connection: RealtimePublicConnection,
        *,
        kind: Literal["asr", "tts"],
        output: _PublicOutput | None = None,
        sdk_model: str | None = None,
    ) -> None:
        self._socket = socket
        self._service = service
        self._connection = connection
        self._session_id = connection.session.session_id
        self._sdk_model = sdk_model
        self._operation_id = realtime_public_operation_id(
            connection.session.plan, connection.handoff.operation_id, kind
        )
        self._execution = connection.execution
        self._limits = connection.session.plan.limits
        self._max_bytes = self._limits["max_message_bytes"]
        self._output = output if output is not None else _PublicOutput()
        self._send_lock = self._output.lock

    def _media_command(self, kind: Literal["asr", "tts"]) -> dict[str, Any]:
        command = json.loads(self._connection.handoff.command_document)
        plan = self._connection.session.plan
        if plan.supports_public_duplex and not plan.defers_duplex_tts:
            command = command["components"][kind]
        if not isinstance(command, dict):
            raise ValueError("Missing fixed realtime media command")
        return command

    async def _send(self, event_type: str, **fields: Any) -> None:
        if self._sdk_model is not None and event_type.startswith("nexus."):
            return
        async with self._send_lock:
            await self._write_event(self._event(event_type, **fields))

    def _event(self, event_type: str, **fields: Any) -> dict[str, Any]:
        event = {"type": event_type, "event_id": "event-" + uuid4().hex, **fields}
        if event_type.startswith("nexus."):
            event.update(
                session_id=self._session_id,
                stream_epoch=self._connection.admission.stream_epoch,
                seq=self._output.seq,
                sent_at=datetime.now(UTC).isoformat(),
            )
        return event

    @staticmethod
    def _encode(event: dict[str, Any]) -> str:
        return json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":"))

    async def _write_event(self, event: dict[str, Any]) -> None:
        try:
            parse("RealtimeEvent", event)
            payload = self._encode(event)
            if len(payload.encode("utf-8")) > self._max_bytes:
                raise ValueError("Event exceeds message limit")
        except ValueError as exc:
            raise RealtimePublicStreamError("Realtime event could not be projected") from exc
        await self._socket.send_text(payload)
        if "seq" in event:
            self._output.seq += 1

    async def _send_error(self, code: str) -> None:
        async with self._send_lock:
            await self._socket.send_json(_error_event(code))

    def _read(self, raw: str) -> RealtimeEvent:
        if len(raw) > self._max_bytes or len(raw.encode("utf-8")) > self._max_bytes:
            raise ValueError("Command exceeds message limit")
        event = parse(
            "RealtimeEvent", json.loads(raw, object_pairs_hook=_object, parse_constant=_nonfinite)
        )
        if event.get("session_id", self._session_id) != self._session_id:
            raise ValueError("Command addresses another session")
        return event

    async def _terminal(
        self, session: RealtimeSession, client_event_id: str | None, *, emit_operation: bool = True
    ) -> None:
        await self._terminals(
            session,
            client_event_id,
            expected={self._operation_id},
            emit={self._operation_id} if emit_operation else set(),
        )

    async def _terminals(
        self,
        session: RealtimeSession,
        client_event_id: str | None,
        *,
        expected: set[str],
        emit: set[str],
    ) -> None:
        operations = session.public_operations
        if (
            session.status not in ("closed", "failed")
            or not session.cleanup_complete
            or len(operations) != len(expected)
            or {op.operation_id for op in operations} != expected
            or any(op.session_id != self._session_id for op in operations)
        ):
            raise RealtimePublicStreamError("The authority did not establish an original terminal")
        projected = []
        for operation in operations:
            try:
                wire = operation_wire(operation)
                reference = terminal_operation_reference(wire)
            except (ValueError, TypeError, OverflowError) as exc:
                raise RealtimePublicStreamError(
                    "The original terminal projection is invalid"
                ) from exc
            if reference is None:
                raise RealtimePublicStreamError("The original operation is not terminal")
            projected.append((operation, wire, reference))
        for operation, wire, reference in projected:
            if operation.operation_id in emit:
                await self._operation_done(operation, wire, reference, client_event_id)
        await self._send(
            "nexus.session.closed",
            status=session.status,
            client_event_id=client_event_id,
            cleanup_state="complete",
            operations=[
                {key: value for key, value in reference.items() if key != "cleanup_state"}
                for _, _, reference in projected
            ],
        )

    async def _operation_done(
        self,
        operation: RealtimeOperation,
        wire: Operation,
        reference: RealtimeTerminalOperation,
        client_event_id: str | None,
    ) -> None:
        await self._send(
            "nexus.operation.done",
            operation_id=reference["operation_id"],
            client_event_id=client_event_id,
            kind=reference["kind"],
            status=reference["status"],
            cleanup_state=reference["cleanup_state"],
            receipt=wire.get("receipt"),
            reason=operation.error_code,
        )

    async def _wait_for_close(self, *, settled: bool = False) -> RealtimeSession:
        while True:
            await asyncio.sleep(_STATUS_POLL_SECONDS)
            session = await self._service.session(self._session_id)
            if session.close_mode is not None and (not settled or session.cleanup_complete):
                return session


class _AsrSocket(_RealtimeSocket):
    def __init__(
        self,
        socket: WebSocket,
        service: RealtimePublicStream,
        connection: RealtimePublicConnection,
        *,
        output: _PublicOutput | None = None,
        sdk_model: str | None = None,
    ) -> None:
        super().__init__(
            socket, service, connection, kind="asr", output=output, sdk_model=sdk_model
        )
        try:
            command = self._media_command("asr")
            pcm = parse_session("PcmDescriptor", command.get("input"))
            self._format = parse(
                "OpenAIPcmFormat", {"type": "audio/pcm", "rate": pcm["sample_rate_hz"]}
            )
            self._sample_rate = pcm["sample_rate_hz"]
        except (KeyError, TypeError, ValueError) as exc:
            raise RealtimePublicStreamError("Pinned PCM is not supported on this route") from exc
        self._input = RealtimeAsrInput(
            sample_rate_hz=self._sample_rate,
            max_input_chunk_ms=self._limits["max_input_chunk_ms"],
            max_segment_ms=self._limits["max_segment_ms"],
            max_session_duration_ms=self._limits["max_session_duration_ms"],
            input_credit_samples=self._limits["input_credit_samples"],
        )
        self._accepted = 0
        self._credit_end = self._execution.opened["input_credit_samples"]
        self._chunk_seq = 0
        self._previous_item_id: str | None = None
        self._commands: dict[bytes, tuple[bytes, _PublicSegment | None]] = {}
        if self._credit_end <= 0 or self._execution.max_pcm_chunk_bytes < PCM_BYTES_PER_SAMPLE:
            raise RealtimePublicStreamError("Gateway did not grant PCM input")
        preview = connection.asr_preview_execution
        if connection.session.plan.has_public_asr_preview != (preview is not None):
            raise RealtimePublicStreamError("Gateway did not open the original ASR preview stage")
        self._preview: RealtimeAsrPreviewRelay | None = None
        if preview is not None and sdk_model is None:
            interval = connection.session.plan.effective_configuration["parameters"]["asr"][
                "preview_interval_ms"
            ]
            if type(interval) is not int or interval <= 0:
                raise RealtimePublicStreamError("Pinned ASR preview interval is invalid")
            self._preview = RealtimeAsrPreviewRelay(
                preview,
                session_id=self._session_id,
                min_window_samples=self._sample_rate * interval // 1000,
                publish=self._publish_preview,
            )

    async def _ready(self) -> None:
        await self._send("session.created", session=self._transcription_session())
        if self._sdk_model is not None:
            return
        configuration = dict(self._connection.session.plan.effective_configuration)
        configuration.pop("degradation", None)  # The stream projects its own effective shape.
        configuration["config_revision"] = "1"
        await self._send(
            "nexus.session.ready",
            effective_configuration=configuration,
            limits=self._connection.session.plan.public_limits,
            input_credit_samples=self._input.credit_samples,
        )

    def _transcription_session(self) -> dict[str, Any]:
        audio_input: dict[str, Any] = {"format": self._format}
        if self._sdk_model is not None:
            parameters = self._connection.session.plan.effective_configuration["parameters"]["asr"]
            transcription = {"model": self._sdk_model}
            if parameters["language"] != "auto":
                transcription["language"] = parameters["language"]
            audio_input.update(transcription=transcription, turn_detection=None)
        return {
            "id": self._session_id,
            "object": "realtime.transcription_session",
            "type": "transcription",
            "audio": {"input": audio_input},
        }

    async def _sdk_session_update(self, event: SessionUpdate) -> None:
        session = event["session"]
        if "nexus" in session:
            raise RealtimeAsrInputError("unsupported_parameter")
        patch = session.get("audio", {}).get("input", {})
        current = self._transcription_session()
        effective = current["audio"]["input"]
        if (
            patch.get("turn_detection") is not None
            or any(
                effective["format"].get(key) != value
                for key, value in patch.get("format", {}).items()
            )
            or any(
                effective["transcription"].get(key) != value
                for key, value in patch.get("transcription", {}).items()
            )
        ):
            raise RealtimeAsrInputError("unsupported_parameter")
        await self._send("session.updated", session=current)

    async def _commands_ack(self, event_id: str | None) -> None:
        await self._send(
            "nexus.input.ack",
            client_event_id=event_id,
            accepted_through_sample=self._input.accepted_through_sample,
            credit_samples=self._input.credit_samples,
        )

    def _segment(self, seq: int, start: int, end: int) -> _PublicSegment:
        suffix = sha256(f"{self._operation_id}:{seq}".encode()).hexdigest()
        return _PublicSegment(
            f"item-{suffix}", self._previous_item_id, f"segment-{suffix}", start, end
        )

    async def _publish_preview(self, preview: StreamAsrPreview) -> bool:
        if self._connection.close_requested:
            return False
        span = preview["sample_span"]
        segment = self._segment(preview["segment_seq"], span["start"], span["end"])
        await self._send(
            "nexus.transcription.hypothesis",
            operation_id=self._operation_id,
            segment_id=segment.segment_id,
            item_id=segment.item_id,
            sample_span=segment.span,
            revision=preview["revision"],
            text=preview["text"],
        )
        return True

    async def _cleared(self, client_event_id: str | None) -> None:
        if client_event_id is None:
            await self._send("input_audio_buffer.cleared")
        else:
            key = f"{self._session_id}:{self._connection.admission.stream_epoch}:{client_event_id}"
            server_event_id = "event-clear-" + sha256(key.encode()).hexdigest()
            await self._send("input_audio_buffer.cleared", event_id=server_event_id)

    async def _announce(self, segment: _PublicSegment, event_id: str | None) -> None:
        await self._send(
            "input_audio_buffer.committed",
            item_id=segment.item_id,
            previous_item_id=segment.previous_item_id,
        )
        await self._send(
            "nexus.transcription.segment_closed",
            operation_id=self._operation_id,
            client_event_id=event_id,
            item_id=segment.item_id,
            segment_id=segment.segment_id,
            content_index=0,
            sample_span=segment.span,
            reason="client_commit",
        )
        await self._commands_ack(event_id)

    async def _commit(self, audio: RealtimeAsrPublicSegment, segment: _PublicSegment) -> None:
        start = self._accepted
        end = start + audio.end_sample - audio.start_sample
        while self._accepted < end:
            if self._connection.close_requested:
                return
            available = min(end, self._credit_end) - self._accepted
            if available <= 0:
                await self._execution_ack(self._accepted)
                if self._credit_end <= self._accepted:
                    raise RealtimePublicStreamError("Gateway exhausted PCM credit")
                continue
            offset = (self._accepted - start) * PCM_BYTES_PER_SAMPLE
            size = min(available * PCM_BYTES_PER_SAMPLE, self._execution.max_pcm_chunk_bytes)
            size -= size % PCM_BYTES_PER_SAMPLE
            await self._execution.send_pcm(
                audio.pcm[offset : offset + size],
                start_sample=self._accepted,
                chunk_seq=self._chunk_seq,
            )
            self._chunk_seq += 1
            await self._execution_ack(self._accepted + size // PCM_BYTES_PER_SAMPLE)
        if self._connection.close_requested:
            return
        await self._execution.commit(audio.segment_seq, start, end)
        await self._result(audio.segment_seq, start, end, segment)

    async def _execution_ack(self, expected: int) -> None:
        while True:
            event = await self._execution.receive()
            if event["type"] != "stream.input.ack":
                raise RealtimePublicStreamError("Gateway did not acknowledge accepted PCM")
            watermark = event["accepted_through_sample"]
            if not self._accepted <= watermark <= expected or event["credit_samples"] < watermark:
                raise RealtimePublicStreamError("Gateway PCM acknowledgement is inconsistent")
            self._credit_end = event["credit_samples"]
            self._accepted = watermark
            if watermark == expected:
                return

    async def _result(self, seq: int, start: int, end: int, segment: _PublicSegment) -> None:
        revision = 0
        while True:
            event = await self._execution.receive()
            if (
                event["type"] not in ("stream.asr.preview", "stream.asr.final", "stream.asr.failed")
                or event["segment_seq"] != seq
                or event["sample_span"] != {"start": start, "end": end}
            ):
                raise RealtimePublicStreamError("Gateway result does not match committed PCM")
            if event["type"] == "stream.asr.failed":
                await self._send(
                    "conversation.item.input_audio_transcription.failed",
                    item_id=segment.item_id,
                    content_index=0,
                    error={
                        "code": "realtime_session_unavailable",
                        "message": _MESSAGES["realtime_session_unavailable"],
                    },
                )
                raise RealtimePublicStreamError("Gateway could not establish the segment outcome")
            if event["revision"] <= revision:
                raise RealtimePublicStreamError("Gateway result revision did not advance")
            revision = event["revision"]
            if event["type"] == "stream.asr.final":
                await self._send(
                    "conversation.item.input_audio_transcription.completed",
                    item_id=segment.item_id,
                    content_index=0,
                    transcript=event["text"],
                    usage={"type": "duration", "seconds": (end - start) / self._sample_rate},
                )
                return
            if self._preview is None and not self._connection.close_requested:
                await self._send(
                    "nexus.transcription.hypothesis",
                    operation_id=self._operation_id,
                    segment_id=segment.segment_id,
                    item_id=segment.item_id,
                    sample_span=segment.span,
                    revision=revision,
                    text=event["text"],
                )

    async def _replay(self, event: RealtimeEvent, segment: _PublicSegment | None) -> None:
        event_id = event.get("event_id")
        if segment is not None:
            await self._announce(segment, event_id)
        elif event["type"] == "input_audio_buffer.append":
            await self._commands_ack(event_id)
        elif event["type"] == "input_audio_buffer.clear":
            await self._cleared(event_id)
            await self._commands_ack(event_id)
        elif event["type"] == "session.update" and self._sdk_model is not None:
            await self._sdk_session_update(event)

    async def _apply(
        self, event: RealtimeEvent, current: asyncio.Task[None] | None
    ) -> asyncio.Task[None] | None:
        if self._sdk_model is not None and event["type"].startswith("nexus."):
            raise RealtimeAsrInputError("unsupported_parameter")
        event_id = event.get("event_id")
        command_key = sha256(event_id.encode()).digest() if event_id is not None else None
        digest = None
        if command_key is not None:
            digest = sha256(json.dumps(event, sort_keys=True, ensure_ascii=True).encode()).digest()
            previous = self._commands.get(command_key)
            if previous is not None:
                if previous[0] != digest:
                    raise RealtimeAsrInputError("idempotency_conflict")
                await self._replay(event, previous[1])
                return None
            if len(self._commands) >= _MAX_COMMAND_IDS:
                raise RealtimeAsrInputError("realtime_capacity")

        segment: _PublicSegment | None = None
        working: asyncio.Task[None] | None = None
        match event["type"]:
            case "session.update" if self._sdk_model is not None:
                await self._sdk_session_update(event)
            case "input_audio_buffer.append":
                start = self._input.accepted_through_sample
                pcm = self._input.append(event["audio"])
                if self._preview is not None:
                    await self._preview.append(pcm, start)
                await self._commands_ack(event_id)
            case "input_audio_buffer.clear":
                self._input.clear()
                if self._preview is not None:
                    await self._preview.reset(self._input.accepted_through_sample)
                await self._cleared(event_id)
                await self._commands_ack(event_id)
            case "input_audio_buffer.commit":
                if current is not None:
                    raise RealtimeAsrInputError("realtime_backpressure")
                audio = self._input.commit()
                segment = self._segment(
                    audio.segment_seq if self._preview is None else self._preview.segment_seq,
                    audio.start_sample,
                    audio.end_sample,
                )
                if self._preview is not None:
                    await self._preview.reset(audio.end_sample)
                self._previous_item_id = segment.item_id
                await self._announce(segment, event_id)
                working = asyncio.create_task(self._commit(audio, segment))
            case "nexus.session.close":
                closed = await self._service.close(self._session_id, event["mode"])
                await self._close(closed, current, client_event_id=event_id)
            case _:
                raise RealtimeAsrInputError("unsupported_parameter")
        if command_key is not None and digest is not None:
            self._commands[command_key] = digest, segment
        return working

    async def _notify_streams(
        self, mode: CancelMode, talker: RealtimeExecutionStream | None = None
    ) -> None:
        async def notify(execution: RealtimeExecutionStream) -> None:
            with suppress(RealtimePublicStreamError, TimeoutError):
                await execution.close(mode)

        await asyncio.gather(
            *(
                notify(execution)
                for execution in (
                    self._execution,
                    self._connection.asr_preview_execution,
                    talker,
                )
                if execution is not None
            )
        )

    async def _preview_interrupted(self, failure: RealtimePublicStreamError) -> RealtimeSession:
        if self._preview is None:
            raise failure
        session = await self._service.session(self._session_id)
        if session.close_mode is None:
            raise failure
        return session

    async def _close(
        self,
        session: RealtimeSession,
        current: asyncio.Task[None] | None,
        *,
        client_event_id: str | None = None,
    ) -> None:
        if session.close_mode is None:
            raise RealtimePublicStreamError("The authority did not establish a close mode")
        self._connection.close_requested = True
        if current is not None and session.close_mode == "abort":
            current.cancel()
        try:
            async with asyncio.timeout(_CLOSE_REPLY_WINDOW_SECONDS):
                if current is not None or not session.cleanup_complete:
                    # Closure is durable. The private transport may already have gone away.
                    await self._notify_streams(session.close_mode)
                if current is not None and session.close_mode == "drain":
                    # The sole Gateway reader can still deliver the committed segment's final.
                    with suppress(RealtimePublicStreamError):
                        await current
                if not session.cleanup_complete:
                    session = await self._wait_for_close(settled=True)
        except TimeoutError:
            return
        await self._terminal(session, client_event_id)

    async def serve(self) -> None:
        await self._ready()
        preview = self._preview
        if preview is not None:
            preview.start()
        receiving = asyncio.create_task(self._socket.receive())
        closing = asyncio.create_task(self._wait_for_close())
        working: asyncio.Task[None] | None = None
        try:
            while not self._connection.close_requested:
                pending: set[asyncio.Task[Any]] = {receiving, closing}
                if working is not None:
                    pending.add(working)
                if preview is not None and preview.pending is not None:
                    pending.add(preview.pending)
                finished, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if closing in finished:
                    await self._close(closing.result(), working)
                    return
                if working is not None and working in finished:
                    working.result()
                    working = None
                if preview is not None and preview.pending in finished:
                    try:
                        await preview.read_event()
                    except RealtimePublicStreamError as failure:
                        await self._close(await self._preview_interrupted(failure), working)
                        return
                if receiving not in finished:
                    continue
                message = receiving.result()
                if message["type"] == "websocket.disconnect":
                    if self._sdk_model is not None and message["code"] == 1000 and working is None:
                        self._connection.drain_on_disconnect = True
                        session = await self._service.close(self._session_id, "drain")
                        if session.close_mode is None:
                            raise RealtimePublicStreamError(
                                "The authority did not establish a close mode"
                            )
                        self._connection.close_requested = True
                        await self._notify_streams(session.close_mode)
                    raise WebSocketDisconnect(message["code"])
                raw = message.get("text")
                try:
                    if not isinstance(raw, str):
                        raise ValueError("Expected text WebSocket message")
                    started = await self._apply(self._read(raw), working)
                    if started is not None:
                        working = started
                except RealtimeAsrInputError as invalid:
                    await self._send_error(invalid.code)
                except SessionConflictError:
                    await self._send_error("realtime_session_conflict")
                except RealtimePublicStreamError as failure:
                    await self._close(await self._preview_interrupted(failure), working)
                    return
                except ValueError, RecursionError:
                    await self._send_error("invalid_realtime_request")
                receiving = asyncio.create_task(self._socket.receive())
        finally:
            tasks = [receiving, closing] if working is None else [receiving, closing, working]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if preview is not None:
                await preview.stop()


@dataclass(frozen=True, slots=True)
class _TtsCommand:
    event_id: str
    digest: bytes
    accepted_text_seq: int
    accepted: int
    committed: int
    finished: bool


type _TtsGatewayEvent = ExecutionStreamControlEvent | RealtimeOutputPcm | None


def _require_tts_start(configuration: dict[str, Any], event: RealtimeEvent) -> None:
    parameters = configuration["parameters"]["tts"]
    if (
        event.get("voice", configuration["voice"]) != configuration["voice"]
        or event.get("text_commit_mode", parameters["text_commit_mode"])
        != parameters["text_commit_mode"]
        or event.get("audio_delivery", parameters["audio_delivery"]) != parameters["audio_delivery"]
    ):
        raise ValueError("TTS start differs from the admitted operation")


class _TtsSocket(_RealtimeSocket):
    def __init__(
        self,
        socket: WebSocket,
        service: RealtimePublicStream,
        connection: RealtimePublicConnection,
        *,
        output: _PublicOutput | None = None,
        parent: RealtimePublicConnection | None = None,
    ) -> None:
        super().__init__(socket, service, connection, kind="tts", output=output)
        if parent is not None:
            if parent.admission.stream_epoch != connection.admission.stream_epoch:
                raise RealtimePublicStreamError("The duplex stream epoch changed")
            self._session_id = parent.session.session_id
            self._operation_id = realtime_public_operation_id(
                parent.session.plan, parent.handoff.operation_id, "tts"
            )
        execution = connection.tts_execution or connection.execution
        if not isinstance(execution, RealtimeTtsExecutionStream):
            raise RealtimePublicStreamError("Gateway has no realtime text transport")
        self._tts = execution
        try:
            command = self._media_command("tts")
            self._audio = parse_session("PcmDescriptor", command["output"])
            opened = self._tts.opened
            self._credit_end = opened["input_credit_codepoints"]
            self._output_window = opened["output_credit_samples"]
            self._output_bound = (
                self._limits["max_output_audio_ms"] * self._audio["sample_rate_hz"] // 1000
            )
            if (
                opened["input_kind"] != "text"
                or not 0 < self._credit_end <= self._limits["input_credit_codepoints"]
                or not 0 < self._output_window <= self._output_bound
            ):
                raise ValueError("Invalid Gateway text or output credit")
        except (KeyError, TypeError, ValueError) as exc:
            raise RealtimePublicStreamError("Pinned TTS output is unavailable") from exc
        self._utterance: str | None = None
        self._pending: _TtsCommand | None = None
        self._commands: dict[str, tuple[bytes, dict[str, Any] | None]] = {}
        self._append_offsets: list[int] = [0]
        self._committed = 0
        self._text_seq = 0
        self._finished: str | None = None
        self._sample = 0
        self._chunk_seq = 0

    async def _ready(self) -> None:
        configuration = dict(self._connection.session.plan.effective_configuration)
        configuration.pop("degradation", None)
        configuration["config_revision"] = "1"
        await self._send(
            "nexus.session.ready",
            effective_configuration=configuration,
            limits=self._connection.session.plan.public_limits,
            input_credit_samples=0,
        )

    async def _start(self, utterance_id: str, event_id: str) -> None:
        self._utterance = utterance_id
        await self._send(
            "nexus.tts.started",
            operation_id=self._operation_id,
            client_event_id=event_id,
            utterance_id=utterance_id,
            audio=self._audio,
            text_credit=self._credit_end,
        )

    async def _apply(self, event: RealtimeEvent, incoming: asyncio.Task[_TtsGatewayEvent]) -> bool:
        """Apply a client command once. Return whether the session is closing."""
        if event["type"] == "nexus.session.close":
            session = await self._service.close(self._session_id, event["mode"])
            await self._close(session, event.get("event_id"), incoming=incoming)
            return True
        if event["type"] not in (
            "nexus.tts.start",
            "nexus.tts.append_text",
            "nexus.tts.commit_text",
            "nexus.tts.finish_text",
            "nexus.tts.cancel",
        ):
            raise ValueError("Expected a realtime TTS command")
        event_id = event["event_id"]
        digest = sha256(json.dumps(event, sort_keys=True, ensure_ascii=False).encode()).digest()
        previous = self._commands.get(event_id)
        if previous is not None:
            if previous[0] != digest:
                await self._send_error("idempotency_conflict")
            elif previous[1] is not None and (
                previous[1]["accepted_through_text_seq"] == len(self._append_offsets) - 1
                and previous[1]["text_credit"] == self._credit_end - self._append_offsets[-1]
            ):
                await self._send("nexus.tts.text_ack", **previous[1])
            return False
        if len(self._commands) >= _MAX_COMMAND_IDS:
            await self._send_error("realtime_capacity")
            return False
        if event["type"] == "nexus.tts.start":
            configuration = self._connection.session.plan.effective_configuration
            _require_tts_start(configuration, event)
            if self._utterance is not None:
                raise ValueError("TTS start differs from the admitted operation")
            await self._start(event["utterance_id"], event_id)
            self._commands[event_id] = (digest, None)
            return False
        if event["utterance_id"] != self._utterance:
            raise ValueError("TTS command addresses another utterance")
        if event["type"] == "nexus.tts.cancel":
            session = await self._service.close(self._session_id, "abort")
            await self._close(session, event_id)
            return True
        if self._finished is not None or self._pending is not None:
            raise ValueError("TTS text is not open for another command")

        public_seq = len(self._append_offsets) - 1
        accepted, committed = self._append_offsets[-1], self._committed
        finished = event["type"] == "nexus.tts.finish_text"
        if event["type"] == "nexus.tts.append_text":
            text = event["text"]
            end = accepted + len(text)
            if event["text_seq"] != public_seq + 1 or not accepted < end <= self._credit_end:
                raise ValueError("TTS text sequence or credit does not match")
            await self._tts.append_text(self._text_seq, accepted, text)
            accepted = end
            public_seq += 1
        elif event["type"] == "nexus.tts.commit_text":
            through = event["through_text_seq"]
            if not 1 <= through <= public_seq or self._append_offsets[through] <= committed:
                raise ValueError("TTS commit does not name an accepted prefix")
            committed = self._append_offsets[through]
            await self._tts.commit_text(self._text_seq, committed)
        else:
            if accepted == 0:
                raise ValueError("Append text before finishing")
            committed = accepted
            await self._tts.finish_text(self._text_seq, committed)
        self._pending = _TtsCommand(event_id, digest, public_seq, accepted, committed, finished)
        return False

    async def _text_ack(self, event: StreamTextAck) -> None:
        command = self._pending
        if (
            command is None
            or event["accepted_through_text_seq"] != self._text_seq
            or event["accepted_through_codepoint"] != command.accepted
            or event["committed_through_codepoint"] != command.committed
            or event["finished"] != command.finished
            or not max(self._credit_end, command.accepted)
            <= event["credit_through_codepoint"]
            <= self._limits["input_credit_codepoints"]
        ):
            raise RealtimePublicStreamError("Gateway TTS acknowledgment disagrees with the command")
        self._credit_end = event["credit_through_codepoint"]
        if command.accepted_text_seq == len(self._append_offsets):
            self._append_offsets.append(command.accepted)
        self._committed = command.committed
        self._text_seq += 1
        if command.finished:
            self._finished = command.event_id
        fields = {
            "operation_id": self._operation_id,
            "utterance_id": self._utterance,
            "client_event_id": command.event_id,
            "accepted_through_text_seq": command.accepted_text_seq,
            "text_credit": self._credit_end - command.accepted,
        }
        self._commands[command.event_id] = (command.digest, fields)
        self._pending = None
        await self._send("nexus.tts.text_ack", **fields)

    async def _pcm(self, frame: RealtimeOutputPcm) -> None:
        if self._utterance is None or self._committed <= 0 or frame.start_sample != self._sample:
            raise RealtimePublicStreamError("Gateway PCM cannot be attributed to committed text")
        remaining = frame.pcm
        async with self._send_lock:
            while remaining:
                event = self._event(
                    "nexus.tts.audio.delta",
                    operation_id=self._operation_id,
                    utterance_id=self._utterance,
                    chunk_seq=self._chunk_seq + 1,
                    start_sample=self._sample,
                    sample_count=len(remaining) // PCM_BYTES_PER_SAMPLE,
                    audio="",
                )
                budget = self._max_bytes - len(self._encode(event).encode("utf-8"))
                max_pcm = (budget // 4 * 3) // PCM_BYTES_PER_SAMPLE * PCM_BYTES_PER_SAMPLE
                if max_pcm <= 0:
                    raise RealtimePublicStreamError("TTS PCM cannot fit the admitted message")
                pcm, remaining = remaining[:max_pcm], remaining[max_pcm:]
                samples = len(pcm) // PCM_BYTES_PER_SAMPLE
                event.update(sample_count=samples, audio=base64.b64encode(pcm).decode("ascii"))
                await self._write_event(event)
                self._sample += samples
                self._chunk_seq += 1
        await self._tts.acknowledge_output(
            self._sample, min(self._output_bound, self._sample + self._output_window)
        )

    async def _gateway_event(self, event: _TtsGatewayEvent) -> bool:
        """Return true after clean transport completion of accepted, nonempty synthesis."""
        if event is None:
            if self._finished is None or self._pending is not None or self._sample == 0:
                raise RealtimePublicStreamError("Gateway ended before completing TTS output")
            return True
        if isinstance(event, RealtimeOutputPcm):
            await self._pcm(event)
        elif event["type"] == "stream.text.ack":
            await self._text_ack(event)
        elif event["type"] != "stream.heartbeat":
            raise RealtimePublicStreamError("Gateway reported an unresolved TTS stream")
        return False

    async def _drain(self, incoming: asyncio.Task[_TtsGatewayEvent]) -> None:
        if self._finished is not None or (self._pending is not None and self._pending.finished):
            event = await incoming
            while not await self._gateway_event(event):
                event = await self._tts.receive_tts()

    async def _close(
        self,
        session: RealtimeSession,
        event_id: str | None,
        *,
        notify_gateway: bool = True,
        incoming: asyncio.Task[_TtsGatewayEvent] | None = None,
    ) -> None:
        if session.close_mode is None:
            raise RealtimePublicStreamError("The authority did not establish a close mode")
        self._connection.close_requested = True
        async with asyncio.timeout(_CLOSE_REPLY_WINDOW_SECONDS):
            if notify_gateway and not session.cleanup_complete:
                with suppress(RealtimePublicStreamError):
                    await self._tts.close(session.close_mode)
            if incoming is not None and session.close_mode == "drain":
                # A REST drain may arrive after finish while accepted PCM is still in flight.
                with suppress(RealtimePublicStreamError):
                    await self._drain(incoming)
            if not session.cleanup_complete:
                session = await self._wait_for_close(settled=True)
        await self._terminal(session, event_id, emit_operation=self._utterance is not None)

    async def serve(self) -> None:
        await self._ready()
        client = asyncio.create_task(self._socket.receive())
        gateway = asyncio.create_task(self._tts.receive_tts())
        closing = asyncio.create_task(self._wait_for_close())
        queued: RealtimeEvent | None = None
        try:
            while True:
                waiting: set[asyncio.Task[Any]] = {gateway, closing}
                if queued is None:
                    waiting.add(client)
                ready, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if closing in ready:
                    await self._close(closing.result(), None, incoming=gateway)
                    return
                if gateway in ready:
                    if await self._gateway_event(gateway.result()):
                        session = await self._service.close(self._session_id, "drain")
                        await self._close(session, self._finished, notify_gateway=False)
                        return
                    gateway = asyncio.create_task(self._tts.receive_tts())
                try:
                    if client in ready:
                        message = client.result()
                        if message["type"] == "websocket.disconnect":
                            raise WebSocketDisconnect(message["code"])
                        raw = message.get("text")
                        if not isinstance(raw, str):
                            raise ValueError("Expected a text WebSocket message")
                        queued = self._read(raw)
                    if queued is not None and (
                        self._pending is None
                        or queued["type"] in ("nexus.tts.cancel", "nexus.session.close")
                    ):
                        event, queued = queued, None
                        if await self._apply(event, gateway):
                            return
                except ValueError, RecursionError:
                    await self._send_error("invalid_realtime_request")
                if client.done() and queued is None:
                    client = asyncio.create_task(self._socket.receive())
        finally:
            for task in (client, gateway, closing):
                task.cancel()
            await asyncio.gather(client, gateway, closing, return_exceptions=True)


class _DuplexSocket(_AsrSocket):
    """One public reader and sequencer over two independently owned private streams."""

    def __init__(
        self, socket: WebSocket, service: RealtimePublicStream, connection: RealtimePublicConnection
    ) -> None:
        super().__init__(socket, service, connection)
        self._deferred_tts = connection.session.plan.defers_duplex_tts
        if connection.tts_execution is None and not self._deferred_tts:
            raise RealtimePublicStreamError("The approved duplex stream is incomplete")
        self._speech = (
            None
            if self._deferred_tts
            else _TtsSocket(socket, service, connection, output=self._output)
        )
        self._tts_operation_id = realtime_public_operation_id(
            connection.session.plan, connection.handoff.operation_id, "tts"
        )
        self._command_lanes: dict[str, str] = {}
        self._tts_cancel_requested = False
        self._tts_finished = False
        self._tts_done = False
        self._tts_cancel_event_id: str | None = None

    def _tts_operation(self, session: RealtimeSession) -> RealtimeOperation | None:
        return next(
            (op for op in session.public_operations if op.operation_id == self._tts_operation_id),
            None,
        )

    async def _watch_duplex(self) -> RealtimeSession:
        while True:
            await asyncio.sleep(_STATUS_POLL_SECONDS)
            session = await self._service.session(self._session_id)
            if session.close_mode is not None:
                return session
            operation = self._tts_operation(session)
            if operation is not None:
                terminal = operation.status not in ("accepted", "running")
                if (
                    operation.cancellation_requested_at is not None
                    and not self._tts_cancel_requested
                ):
                    return session
                if (
                    terminal
                    and not self._tts_done
                    and (operation.cancellation_requested_at is not None or self._tts_finished)
                ):
                    return session

    async def _cancel_transport(self) -> None:
        # The ledger already fences this stage. The notification accelerates the
        # private stream exit without delaying ASR or claiming stop evidence.
        speech = self._speech
        if speech is None:
            return
        with suppress(RealtimePublicStreamError, TimeoutError):
            async with asyncio.timeout(_STATUS_POLL_SECONDS):
                await speech._tts.close("abort")

    async def _read_tts_cancel(self) -> RealtimeOperation | None:
        operation = await self._service.operation(self._tts_operation_id)
        if operation.session_id != self._session_id or operation.kind != "tts":
            raise RealtimePublicStreamError("The authority did not return the original TTS stage")
        return operation if operation.cancellation_requested_at is not None else None

    async def _publish_tts_terminal(self, operation: RealtimeOperation) -> None:
        if self._tts_done:
            return
        wire = operation_wire(operation)
        reference = terminal_operation_reference(wire)
        if reference is not None:
            await self._operation_done(operation, wire, reference, self._tts_cancel_event_id)
            self._tts_done = True

    def _claim_command(self, event: RealtimeEvent, lane: str) -> None:
        key = event.get("event_id")
        if key is None:
            return
        previous = self._command_lanes.get(key)
        if previous is not None and previous != lane:
            raise RealtimeAsrInputError("idempotency_conflict")
        if previous is None:
            if len(self._command_lanes) >= _MAX_COMMAND_IDS:
                raise RealtimeAsrInputError("realtime_capacity")
            self._command_lanes[key] = lane

    async def _close_both(
        self,
        session: RealtimeSession,
        event_id: str | None,
        asr: asyncio.Task[None] | None,
        tts: asyncio.Task[_TtsGatewayEvent] | None,
    ) -> None:
        mode = session.close_mode
        if mode is None:
            raise RealtimePublicStreamError("The authority did not establish a close mode")
        self._connection.close_requested = True

        async def drain(waiting: Awaitable[None]) -> None:
            with suppress(RealtimePublicStreamError):
                await waiting

        try:
            async with asyncio.timeout(_CLOSE_REPLY_WINDOW_SECONDS):
                speech = self._speech
                if mode == "abort":
                    for task in (asr, tts):
                        if task is not None:
                            task.cancel()
                if not session.cleanup_complete:
                    await self._notify_streams(
                        mode, speech._tts if tts is not None and speech is not None else None
                    )
                if mode == "drain":
                    readers = []
                    if asr is not None:
                        readers.append(drain(asr))
                    if tts is not None and speech is not None:
                        readers.append(drain(speech._drain(tts)))
                    await asyncio.gather(*readers)
                if not session.cleanup_complete:
                    session = await self._wait_for_close(settled=True)
        except TimeoutError:
            return
        ids = {self._operation_id}
        if not self._deferred_tts or self._tts_operation(session) is not None:
            ids.add(self._tts_operation_id)
        emit = {self._operation_id} if self._tts_done else ids
        await self._terminals(session, event_id, expected=ids, emit=emit)

    async def serve(self) -> None:
        async with AsyncExitStack() as streams:
            await self._serve_duplex(streams)

    async def _serve_duplex(self, streams: AsyncExitStack) -> None:
        await self._ready()
        handoff = self._connection.handoff
        preview_execution = self._connection.asr_preview_execution
        _DUPLEX_LOG.info(
            "realtime_duplex_ready %s",
            json.dumps(
                {
                    "deployment_id": handoff.deployment_id,
                    "session_id": handoff.session_id,
                    "operation_id": handoff.operation_id,
                    "attempt_id": handoff.attempt_id,
                    "stream_epoch": handoff.stream_epoch,
                    "asr_operation_id": self._operation_id,
                    "tts_operation_id": self._tts_operation_id,
                    "asr_preview_submit_intent_id": (
                        preview_execution.opened["submit_intent_id"]
                        if preview_execution is not None
                        else None
                    ),
                    "tts_submit_intent_id": (
                        self._speech._tts.opened["submit_intent_id"] if self._speech else None
                    ),
                },
                separators=(",", ":"),
            ),
        )
        preview = self._preview
        if preview is not None:
            preview.start()
        client = asyncio.create_task(self._socket.receive())
        closing = asyncio.create_task(self._watch_duplex())
        asr: asyncio.Task[None] | None = None
        tts: asyncio.Task[_TtsGatewayEvent] | None = (
            asyncio.create_task(self._speech._tts.receive_tts())
            if self._speech is not None
            else None
        )
        opening: asyncio.Task[RealtimePublicConnection] | None = None
        deferred_start: RealtimeEvent | None = None
        child_connection: RealtimePublicConnection | None = None
        queued_text: RealtimeEvent | None = None
        notification: asyncio.Task[None] | None = None

        def detach_tts() -> None:
            nonlocal notification, tts, queued_text, opening
            self._tts_cancel_requested = True
            queued_text = None
            tasks = [task for task in (tts, opening) if task is not None]
            tts, opening = None, None
            if tasks:
                for task in tasks:
                    task.cancel()

                async def notify() -> None:
                    await asyncio.gather(*tasks, return_exceptions=True)
                    await self._cancel_transport()

                notification = asyncio.create_task(notify())

        try:
            while True:
                waiting: set[asyncio.Task[Any]] = {client, closing}
                waiting.update(task for task in (asr, tts, opening) if task is not None)
                if preview is not None and preview.pending is not None:
                    waiting.add(preview.pending)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                if closing in done:
                    session = closing.result()
                    if session.close_mode is not None:
                        await self._close_both(session, None, asr, tts)
                        return
                    if (operation := self._tts_operation(session)) is not None:
                        if operation.cancellation_requested_at is not None:
                            detach_tts()
                        await self._publish_tts_terminal(operation)
                    closing = asyncio.create_task(self._watch_duplex())
                if asr is not None and asr in done:
                    asr.result()
                    asr = None
                if preview is not None and preview.pending in done:
                    try:
                        await preview.read_event()
                    except RealtimePublicStreamError as failure:
                        await self._close_both(
                            await self._preview_interrupted(failure), None, asr, tts
                        )
                        return
                if opening is not None and opening in done:
                    ready, opening = opening, None
                    try:
                        child_connection = ready.result()
                    except SessionRejectedError, SessionUnavailableError, RealtimePublicStreamError:
                        operation = await self._read_tts_cancel()
                        if operation is None:
                            await self._service.cancel_tts_operation(
                                self._tts_operation_id,
                                None,
                                connection_id=self._connection.admission.connection_id,
                            )
                            await self._send_error("realtime_session_unavailable")
                        else:
                            await self._publish_tts_terminal(operation)
                        detach_tts()
                    else:
                        if deferred_start is None:
                            raise RealtimePublicStreamError("Missing original TTS start")
                        self._speech = _TtsSocket(
                            self._socket,
                            self._service,
                            child_connection,
                            output=self._output,
                            parent=self._connection,
                        )
                        tts = asyncio.create_task(self._speech._tts.receive_tts())
                        await self._speech._apply(deferred_start, tts)
                        _DUPLEX_LOG.info(
                            "realtime_duplex_tts_ready %s",
                            json.dumps(
                                {
                                    "session_id": self._session_id,
                                    "tts_operation_id": self._tts_operation_id,
                                    "tts_submit_intent_id": self._speech._tts.opened[
                                        "submit_intent_id"
                                    ],
                                },
                                separators=(",", ":"),
                            ),
                        )
                speech = self._speech
                if speech is not None and tts is not None and tts in done:
                    try:
                        if await speech._gateway_event(tts.result()):
                            tts = None
                            if child_connection is not None:
                                await self._service.finish_duplex_tts(
                                    self._connection, child_connection
                                )
                                self._tts_finished = True
                        else:
                            tts = asyncio.create_task(speech._tts.receive_tts())
                    except RealtimePublicStreamError:
                        # A REST cancellation can fence the private stream before the poll sees it.
                        operation = await self._read_tts_cancel()
                        if operation is None:
                            raise
                        detach_tts()
                        await self._publish_tts_terminal(operation)

                try:
                    if client in done:
                        message = client.result()
                        if message["type"] == "websocket.disconnect":
                            raise WebSocketDisconnect(message["code"])
                        client = asyncio.create_task(self._socket.receive())
                        raw = message.get("text")
                        if not isinstance(raw, str):
                            raise ValueError("Expected a text WebSocket message")
                        event = self._read(raw)
                        if event["type"] == "nexus.session.close":
                            self._claim_command(event, "session")
                            session = await self._service.close(self._session_id, event["mode"])
                            await self._close_both(session, event["event_id"], asr, tts)
                            return
                        if event["type"] == "nexus.tts.cancel":
                            self._claim_command(event, "tts-cancel")
                            event_id = event.get("event_id")
                            utterance = (
                                speech._utterance
                                if speech is not None
                                else deferred_start.get("utterance_id")
                                if deferred_start
                                else None
                            )
                            if not isinstance(event_id, str) or event["utterance_id"] != utterance:
                                raise ValueError("Cancel must identify the current TTS utterance")
                            try:
                                receipt = await self._service.cancel_tts_operation(
                                    self._tts_operation_id,
                                    event_id if is_realtime_idempotency_key(event_id) else None,
                                    connection_id=self._connection.admission.connection_id,
                                )
                            except SessionUnavailableError:
                                # The authority watcher will recover any committed cancellation.
                                await self._send_error("tts_cancellation_outcome_unknown")
                            else:
                                if receipt.accepted:
                                    if self._tts_cancel_event_id is None:
                                        self._tts_cancel_event_id = event_id
                                    detach_tts()
                        elif event["type"].startswith("nexus.tts."):
                            if self._tts_cancel_requested:
                                raise RealtimeAsrInputError("tts_stage_cancel_requested")
                            self._claim_command(event, "tts")
                            if (
                                self._deferred_tts
                                and speech is None
                                and event["type"] == "nexus.tts.start"
                            ):
                                _require_tts_start(
                                    self._connection.session.plan.effective_configuration, event
                                )
                                child = await self._service.begin_duplex_tts(
                                    self._connection, dict(event)
                                )
                                if deferred_start is None:
                                    deferred_start = event
                                    opening = asyncio.create_task(
                                        streams.enter_async_context(
                                            self._service.open_duplex_tts(child)
                                        )
                                    )
                            else:
                                if tts is None or queued_text is not None:
                                    raise RealtimeAsrInputError("realtime_backpressure")
                                queued_text = event
                        else:
                            self._claim_command(event, "asr")
                            asr = await self._apply(event, asr) or asr
                except RealtimeAsrInputError as invalid:
                    await self._send_error(invalid.code)
                except SessionConflictError:
                    await self._send_error("realtime_session_conflict")
                except RealtimePublicStreamError as failure:
                    await self._close_both(await self._preview_interrupted(failure), None, asr, tts)
                    return
                except ValueError, RecursionError:
                    await self._send_error("invalid_realtime_request")
                if (
                    speech is not None
                    and tts is not None
                    and queued_text is not None
                    and speech._pending is None
                ):
                    command, queued_text = queued_text, None
                    try:
                        await speech._apply(command, tts)
                    except RealtimePublicStreamError:
                        operation = await self._read_tts_cancel()
                        if operation is None:
                            raise
                        detach_tts()
                        await self._publish_tts_terminal(operation)
                    except ValueError, RecursionError:
                        await self._send_error("invalid_realtime_request")
        finally:
            tasks = [
                task
                for task in (client, closing, asr, tts, opening, notification)
                if task is not None
            ]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if preview is not None:
                await preview.stop()


def create_realtime_stream_router(
    get_stream: Callable[[], RealtimePublicStream | None],
    *,
    allowed_hosts: frozenset[str],
    allowed_origins: frozenset[str],
    get_sessions: Callable[[], RealtimeSessions | None] | None = None,
    sdk_defaults: tuple[str, dict[str, Any]] | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.websocket(REALTIME_STREAM_PATH)
    async def realtime_stream(socket: WebSocket) -> None:
        service = get_stream()
        if service is None:
            await _deny(socket, 403, "realtime_feature_disabled")
            return
        if (
            socket.scope["scheme"] != "wss"
            or rejected_authority(socket.headers, allowed_hosts, allowed_origins) is not None
        ):
            await _deny(socket, 403, "realtime_origin_rejected")
            return
        try:
            ((key, value),) = socket.query_params.multi_items()
            if key == "session_id":
                identifier(value)
            elif key != "model" or not 1 <= len(value) <= 128:
                raise ValueError("Expected one session_id or model")
        except ValueError:
            await _deny(socket, 400, "invalid_realtime_request")
            return

        accepted = False
        close_code = 1000
        loop = asyncio.get_running_loop()
        start = loop.time()
        try:
            async with asyncio.timeout(_HANDSHAKE_SECONDS) as timeout:
                sdk_model = None
                if key == "model":
                    sessions = get_sessions() if get_sessions is not None else None
                    if sessions is None or sdk_defaults is None:
                        await _deny(socket, 503, "realtime_session_unavailable")
                        return
                    sdk_model, request = sdk_defaults
                    if value != sdk_model:
                        await _deny(socket, 404, "model_not_found")
                        return
                    session = await run_in_threadpool(sessions.create, request, None)
                    if not session.plan.supports_public_review:
                        raise RealtimePublicStreamError("SDK compatibility requires an ASR session")
                else:
                    session = await service.session(value)
                async with service.open(session) as connection:
                    transport: _AsrSocket | _TtsSocket
                    if session.plan.supports_public_duplex:
                        transport = _DuplexSocket(socket, service, connection)
                    elif session.plan.supports_public_tts:
                        transport = _TtsSocket(socket, service, connection)
                    else:
                        transport = _AsrSocket(socket, service, connection, sdk_model=sdk_model)
                    deadline = start + connection.duration_seconds
                    if deadline <= loop.time():
                        raise TimeoutError
                    timeout.reschedule(deadline)
                    await socket.accept()
                    accepted = True
                    await transport.serve()
        except WebSocketDisconnect:
            return
        except SessionNotFoundError:
            if not accepted:
                await _deny(socket, 404, "realtime_session_not_found")
            else:
                close_code = 1011
        except SessionConflictError:
            if not accepted:
                await _deny(socket, 409, "realtime_session_conflict")
            else:
                close_code = 1011
        except SessionOutcomeUnknownError:
            if not accepted:
                code = "realtime_session_keyless_outcome_unknown"
                await _deny(socket, _SESSION_ERRORS[code][0], code)
            else:
                close_code = 1011
        except SessionRejectedError as refusal:
            if accepted:
                close_code = 1011
            elif refusal.code in ("realtime_session_closed", "realtime_session_expired"):
                await _deny(socket, 409, "realtime_session_conflict")
            else:
                await _deny(socket, 503, "realtime_session_unavailable")
        except RealtimePublicStreamError, SessionUnavailableError, TimeoutError:
            if accepted:
                close_code = 1011
                if socket.client_state is WebSocketState.CONNECTED:
                    with suppress(WebSocketDisconnect):
                        await socket.send_json(
                            _error_event("realtime_session_unavailable", unavailable=True)
                        )
            else:
                await _deny(socket, 503, "realtime_session_unavailable")
        finally:
            if (
                accepted
                and socket.application_state is WebSocketState.CONNECTED
                and socket.client_state is WebSocketState.CONNECTED
            ):
                with suppress(WebSocketDisconnect):
                    await socket.close(close_code)

    return router
