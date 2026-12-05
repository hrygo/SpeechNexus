"""Authenticated Gateway transport for realtime ASR preview and review."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address, ip_address
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from speechnexus_contracts.execution_stream_models import StreamOpen
from starlette.concurrency import run_in_threadpool
from starlette.types import Message
from starlette.websockets import WebSocketState

from speechnexus_gateway.application.execution_pcm import PcmInputError, pcm_message_bytes
from speechnexus_gateway.application.realtime_asr_pcm import RealtimeAsrPcm
from speechnexus_gateway.application.realtime_asr_processing import (
    RealtimeAsrCompletedSegment,
    RealtimeAsrProcessorFactory,
    RealtimeAsrSegment,
    RealtimeAsrSegmentProcessor,
)
from speechnexus_gateway.application.realtime_stream_opening import RealtimeStreamOpening
from speechnexus_gateway.application.realtime_tts_text import RealtimeTtsStreamProcessor
from speechnexus_gateway.domain.realtime_stream import (
    RealtimeAsrStageRole,
    RealtimePcmFormatError,
    RealtimeStreamClaim,
    RealtimeStreamDrainingError,
    RealtimeStreamIdentity,
    RealtimeStreamNotFoundError,
)
from speechnexus_gateway.domain.submission import (
    ComponentCredentialInvalidError,
    ExecutionRejectedError,
    SubmissionStoreError,
)
from speechnexus_gateway.interfaces.http.control_security import ComponentCredential
from speechnexus_gateway.interfaces.http.realtime_stream_socket import (
    STREAM_PATH,
    PrematureInputError,
    StreamEvents,
    TransportClosedError,
    deny,
    parse_control,
    read_open,
)
from speechnexus_gateway.interfaces.http.realtime_tts_stream import serve_realtime_tts


@dataclass(slots=True)
class _PreviewState:
    interval_samples: int
    segment_seq: int = 0
    request_seq: int = 0
    requested_through: int = 0
    revision: int = 0


class _AsrStream:
    def __init__(
        self,
        socket: WebSocket,
        service: RealtimeStreamOpening,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        proposed: StreamOpen,
        events: StreamEvents,
    ) -> None:
        self._socket = socket
        self._service = service
        self._opening = opening
        self._claim = claim
        self._media_lock = asyncio.Lock()
        self._input_seq = proposed["seq"]
        pcm = claim.pcm
        self._events = events
        self._events.limit = min(self._events.limit, pcm.max_message_bytes)
        interval = claim.preview_interval_samples
        self._preview = None if interval is None else _PreviewState(interval)
        segment_samples = pcm.samples(pcm.max_segment_ms)
        self._pcm = RealtimeAsrPcm(
            stream_epoch=opening.stream_epoch,
            max_message_bytes=min(
                self._events.limit, pcm_message_bytes(pcm.samples(pcm.max_input_chunk_ms))
            ),
            proposed_credit_samples=min(proposed["input_credit_samples"], pcm.input_credit_samples),
            buffer_capacity_samples=segment_samples,
            max_segment_samples=segment_samples,
            max_total_samples=pcm.samples(pcm.max_session_duration_ms),
        )

    async def _ensure_current(self) -> None:
        await run_in_threadpool(self._service.ensure_current, self._opening, self._claim)

    async def opened(self, receive: asyncio.Task[Message]) -> None:
        await self._ensure_current()
        if receive.done():
            message = receive.result()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message["code"])
            raise PrematureInputError
        await self._events.send(
            "stream.opened",
            attempt_id=self._opening.attempt_id,
            submit_intent_id=self._opening.submit_intent_id,
            fencing_token=self._opening.fencing_token,
            input_credit_samples=self._pcm.credit_samples,
            output_credit_samples=0,
            max_message_bytes=self._events.limit,
            input_kind="pcm",
            input_credit_codepoints=0,
        )

    async def _ack(self) -> None:
        await self._events.send(
            "stream.input.ack",
            accepted_through_sample=self._pcm.accepted_samples,
            credit_samples=self._pcm.credit_samples,
        )

    async def _next(self, message: Message) -> RealtimeAsrSegment | None:
        try:
            pcm = message.get("bytes")
            if isinstance(pcm, bytes):
                async with self._media_lock:
                    await self._ensure_current()
                    self._pcm.accept(pcm)
                    await self._ack()
                return None
            event = parse_control(message, self._events.limit)
            if event["type"] not in (
                "stream.close",
                "stream.heartbeat",
                "stream.asr.commit",
                "stream.asr.preview.reset",
            ):
                raise ValueError("Unexpected ASR control event")
            if (
                event["stream_id"] != self._opening.stream_id
                or event["stream_epoch"] != self._opening.stream_epoch
                or event["operation_id"] != self._opening.operation_id
            ):
                raise PcmInputError("stale_epoch", "Control does not match the active stream")
            if event["seq"] <= self._input_seq:
                raise PcmInputError("chunk_gap", "ASR control sequence did not advance")
            self._input_seq = event["seq"]
            if event["type"] == "stream.close":
                draining = event["mode"] == "drain"
                if draining:
                    self._events.drain()
                else:
                    self._events.stop()
                raise TransportClosedError(drain=draining)
            async with self._media_lock:
                await self._ensure_current()
                if event["type"] == "stream.heartbeat":
                    await self._events.send(
                        "stream.heartbeat",
                        input_watermark=self._pcm.accepted_samples,
                        output_watermark=0,
                    )
                    return None
                if event["attempt_id"] != self._opening.attempt_id:
                    raise PcmInputError("stale_epoch", "Control does not match the active attempt")
                preview = self._preview
                if event["type"] == "stream.asr.preview.reset":
                    if preview is None:
                        raise PcmInputError(
                            "invalid_envelope", "Reset requires an ASR preview stage"
                        )
                    if event["segment_seq"] != preview.segment_seq:
                        raise PcmInputError("chunk_gap", "Reset does not match the open segment")
                    through = event["through_sample"]
                    self._pcm.discard_prefix(through)
                    preview.segment_seq += 1
                    preview.requested_through = through
                    preview.revision = 0
                    await self._ack()
                    return None
                if preview is not None:
                    raise PcmInputError("invalid_envelope", "Commit requires an ASR review stage")
                span = event["sample_span"]
                data = self._pcm.commit(event["segment_seq"], span["start"], span["end"])
                return RealtimeAsrSegment(
                    event["segment_seq"],
                    span["start"],
                    span["end"],
                    self._claim.pcm.sample_rate_hz,
                    data,
                )
        except RealtimeStreamDrainingError:
            self._events.drain()
            raise TransportClosedError(drain=True) from None
        except PcmInputError as error:
            await self._events.error(error.code, str(error))
        except ValueError, RecursionError:
            await self._events.error("invalid_envelope", "Invalid ASR control event")
        return None

    async def _review_segment(
        self, processor: RealtimeAsrSegmentProcessor, segment: RealtimeAsrSegment
    ) -> None:
        fields = {
            "attempt_id": self._opening.attempt_id,
            "segment_seq": segment.segment_seq,
            "sample_span": {"start": segment.start_sample, "end": segment.end_sample},
        }
        revision = 0
        publication_error: ExecutionRejectedError | SubmissionStoreError | None = None

        async def preview(text: str) -> None:
            nonlocal revision, publication_error
            if self._events.stopped or publication_error is not None:
                return
            try:
                await self._ensure_current()
            except (ExecutionRejectedError, SubmissionStoreError) as error:
                # Fencing suppresses output. Keep reading an already-issued
                # native request so its own terminal answer can settle it.
                publication_error = error
                return
            revision += 1
            try:
                await self._events.send(
                    "stream.asr.preview", **fields, revision=revision, text=text
                )
            except TransportClosedError:
                return

        await self._ensure_current()
        try:
            result = await processor.transcribe(segment, on_preview=preview)
            if isinstance(result, RealtimeAsrCompletedSegment):
                dispatch = result.dispatch
                intent = dispatch.intent
                if (intent.segment_seq, intent.start_sample, intent.end_sample) != (
                    segment.segment_seq,
                    segment.start_sample,
                    segment.end_sample,
                ):
                    raise SubmissionStoreError("ASR final differs from the active committed span")

                async def authorize() -> bool:
                    return await run_in_threadpool(
                        self._service.ensure_asr_final,
                        self._opening,
                        self._claim,
                        dispatch,
                        draining=self._events.draining,
                    )

                await self._events.send_asr_final(
                    authorize, **fields, revision=revision + 1, text=result.text
                )
            else:
                if self._events.stopped:
                    return
                if publication_error is not None:
                    raise publication_error
                await self._ensure_current()
                await self._events.send(
                    "stream.asr.final", **fields, revision=revision + 1, text=result
                )
            if self._events.draining:
                raise TransportClosedError
        except (
            ExecutionRejectedError,
            SubmissionStoreError,
            WebSocketDisconnect,
            TransportClosedError,
        ):
            raise
        except Exception:
            if self._events.stopped:
                raise _SegmentUncertainError from None
            await self._ensure_current()
            await self._events.send(
                "stream.asr.failed",
                **fields,
                error={
                    "code": "cleanup_unknown",
                    "message": "The ASR segment outcome requires reconciliation.",
                    "retryable": False,
                },
            )
            raise _SegmentUncertainError from None
        async with self._media_lock:
            before = self._pcm.credit_samples
            self._pcm.finish_segment()
            if self._pcm.credit_samples > before:
                await self._ack()

    def _next_prefix(self, preview: _PreviewState) -> RealtimeAsrSegment | None:
        end_sample = self._pcm.accepted_samples
        if end_sample - preview.requested_through < preview.interval_samples:
            return None
        segment = RealtimeAsrSegment(
            preview.request_seq,
            self._pcm.buffer_start_sample,
            end_sample,
            self._claim.pcm.sample_rate_hz,
            self._pcm.snapshot_prefix(),
        )
        preview.request_seq += 1
        preview.requested_through = end_sample
        return segment

    async def _preview_prefix(
        self,
        processor: RealtimeAsrSegmentProcessor,
        segment: RealtimeAsrSegment,
        preview: _PreviewState,
        segment_seq: int,
    ) -> None:
        last_text = ""
        publication_error: ExecutionRejectedError | SubmissionStoreError | None = None

        async def publish(text: str) -> None:
            nonlocal last_text, publication_error
            if not text.strip() or text == last_text:
                return
            async with self._media_lock:
                if (
                    self._events.stopped
                    or preview.segment_seq != segment_seq
                    or publication_error is not None
                ):
                    return
                try:
                    await self._ensure_current()
                except RealtimeStreamDrainingError:
                    self._events.drain()
                    return
                except (ExecutionRejectedError, SubmissionStoreError) as error:
                    # Finish reading this original request so its terminal can settle it.
                    publication_error = error
                    return
                await self._events.send(
                    "stream.asr.preview",
                    attempt_id=self._opening.attempt_id,
                    segment_seq=segment_seq,
                    sample_span={"start": segment.start_sample, "end": segment.end_sample},
                    revision=preview.revision + 1,
                    text=text,
                )
                preview.revision += 1
                last_text = text

        try:
            result = await processor.transcribe(segment, on_preview=publish)
            text = result.text if isinstance(result, RealtimeAsrCompletedSegment) else result
            await publish(text)
            if publication_error is not None:
                raise publication_error
            if self._events.draining:
                raise TransportClosedError(drain=True)
        except (
            ExecutionRejectedError,
            SubmissionStoreError,
            WebSocketDisconnect,
            TransportClosedError,
        ):
            raise
        except Exception:
            raise _SegmentUncertainError from None

    async def serve(
        self, processor: RealtimeAsrSegmentProcessor, receive: asyncio.Task[Message]
    ) -> None:
        working: asyncio.Task[None] | None = None
        try:
            while True:
                pending: set[asyncio.Task[Any]] = {receive}
                if working is not None:
                    pending.add(working)
                completed, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                if receive in completed and receive.result()["type"] == "websocket.disconnect":
                    return
                if working is not None and working in completed:
                    working.result()
                    working = None
                if receive in completed:
                    segment = await self._next(receive.result())
                    if segment is not None:
                        working = asyncio.create_task(self._review_segment(processor, segment))
                    receive = asyncio.create_task(self._socket.receive())
                preview = self._preview
                if working is None and preview is not None:
                    prefix = self._next_prefix(preview)
                    if prefix is not None:
                        working = asyncio.create_task(
                            self._preview_prefix(processor, prefix, preview, preview.segment_seq)
                        )
        except TransportClosedError as closing:
            if closing.drain and working is not None:
                # The session deadline still bounds the accepted segment.
                # No transport close can serve as evidence for a failed read.
                await working
            raise
        finally:
            tasks = [receive] if working is None else [receive, working]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class _SegmentUncertainError(Exception):
    """Processor failed without authoritative completion or stop evidence."""


def _secure_stream(socket: WebSocket, trusted_proxy_ip: IPv4Address | IPv6Address | None) -> bool:
    scheme = socket.scope["scheme"]
    if scheme == "wss":
        return True
    peer = socket.client
    if scheme != "ws" or peer is None or trusted_proxy_ip is None:
        return False
    try:
        # Uvicorn's proxy-header handling is disabled, so this is the TCP peer.
        return ip_address(peer.host) == trusted_proxy_ip and socket.headers.getlist(
            "x-forwarded-proto"
        ) == ["https"]
    except ValueError:
        return False


def create_realtime_asr_router(
    credential: ComponentCredential,
    *,
    trusted_proxy_ip: IPv4Address | IPv6Address | None = None,
) -> APIRouter:
    router = APIRouter()

    @router.websocket(STREAM_PATH)
    async def realtime_stream(socket: WebSocket) -> None:
        headers = socket.headers.getlist("authorization")
        if not _secure_stream(socket, trusted_proxy_ip) or len(headers) != 1 or socket.query_params:
            await socket.close(code=1008)
            return
        try:
            credential.require_header(headers[0])
        except ComponentCredentialInvalidError:
            await socket.close(code=1008)
            return
        service = socket.app.state.realtime_stream_opening
        factories: dict[RealtimeAsrStageRole, RealtimeAsrProcessorFactory] = (
            socket.app.state.realtime_asr_processor_factories
        )
        tts: RealtimeTtsStreamProcessor | None = socket.app.state.realtime_tts_processor
        asr_ready = bool(factories) and isinstance(service, RealtimeStreamOpening)
        await socket.accept()
        if not asr_ready and tts is None:
            await socket.close(code=1013)
            return
        try:
            proposed, opening = await read_open(socket)
        except WebSocketDisconnect:
            return
        except ExecutionRejectedError, ValueError, TimeoutError, RecursionError:
            await socket.close(code=1002)
            return
        events = StreamEvents(socket, opening, proposed["max_message_bytes"])
        if proposed["input_kind"] == "text":
            if tts is None:
                await socket.close(code=1013)
                return
            await serve_realtime_tts(socket, opening, proposed, tts, events)
            return
        if proposed.get("output") is not None:
            await socket.close(code=1002)
            return
        if not factories or not isinstance(service, RealtimeStreamOpening):
            await socket.close(code=1013)
            return
        descriptor = proposed["input"]
        assert descriptor is not None  # The contract requires a descriptor in PCM mode.
        try:
            claim = await run_in_threadpool(
                service.claim,
                opening,
                pcm_sample_rate_hz=descriptor["sample_rate_hz"],
                required_stage_role=next(iter(factories)) if len(factories) == 1 else None,
            )
            processor_factory = factories[claim.pcm.stage_role]
            stream = _AsrStream(socket, service, opening, claim, proposed, events)
            duration = (claim.request.identity.deadline_at - claim.claimed_at).total_seconds()
            receive = asyncio.create_task(socket.receive())
            try:
                async with asyncio.timeout(duration), processor_factory(claim) as processor:
                    await stream.opened(receive)
                    await stream.serve(processor, receive)
            finally:
                receive.cancel()
                await asyncio.gather(receive, return_exceptions=True)
        except TransportClosedError:
            await socket.close(code=1000)
        except PrematureInputError:
            await socket.close(code=1002)
        except _SegmentUncertainError:
            await socket.close(code=1011)
        except WebSocketDisconnect:
            return
        except RealtimeStreamNotFoundError:
            await deny(events, socket, "execution_not_found", "The prepared stream is unavailable.")
        except RealtimePcmFormatError:
            await deny(events, socket, "unsupported_format", "The PCM format is not admitted.")
        except ExecutionRejectedError:
            await deny(
                events, socket, "execution_fenced", "The stream authority refused execution."
            )
        except SubmissionStoreError:
            await deny(events, socket, "cleanup_unknown", "The stream authority is unavailable.")
        except Exception:
            if socket.client_state is WebSocketState.CONNECTED:
                if not events.stopped:
                    await events.error("adapter_failure", "The realtime processor is unavailable.")
                await socket.close(code=1011)

    return router
