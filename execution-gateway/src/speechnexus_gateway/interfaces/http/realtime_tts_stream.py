"""Authenticated text input and ordered binary PCM for one realtime TTS stream."""

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from time import monotonic_ns

from fastapi import WebSocket, WebSocketDisconnect
from speechnexus_contracts.execution_stream_models import StreamOpen
from starlette.concurrency import run_in_threadpool
from starlette.types import Message
from starlette.websockets import WebSocketState

from speechnexus_gateway.application.execution_pcm import (
    PcmInputError,
    encode_pcm_output,
    pcm_message_capacity,
)
from speechnexus_gateway.application.realtime_tts_text import (
    RealtimeTtsStreamProcessor,
    RealtimeTtsTextAck,
    RealtimeTtsTextCommand,
    RealtimeTtsTextError,
    RealtimeTtsTextReceipt,
)
from speechnexus_gateway.domain.realtime_stream import (
    RealtimePcmFormatError,
    RealtimeStreamIdentity,
    RealtimeStreamNotFoundError,
    RealtimeTtsClaim,
)
from speechnexus_gateway.domain.submission import (
    ExecutionRejectedError,
    SubmissionOutcomeUnknownError,
    SubmissionStoreError,
    hard_output_ceiling_samples,
)
from speechnexus_gateway.interfaces.http.realtime_stream_socket import (
    PrematureInputError,
    StreamEvents,
    deny,
    parse_control,
)

_LOGGER = logging.getLogger("uvicorn.error.speechnexus.realtime_tts")


class _TtsStreamAbortedError(Exception):
    """The peer closed the transport before successful text completion."""


class _PcmOutput:
    def __init__(
        self, claim: RealtimeTtsClaim, events: StreamEvents, ensure_active: Callable[[], None]
    ) -> None:
        self._events = events
        self._ensure_active = ensure_active
        self._opening = claim.opening
        self.first_unit_frozen_at_ns: int | None = None
        self._max_frame_samples = pcm_message_capacity(claim.max_message_bytes)
        self._ceiling = hard_output_ceiling_samples(
            max_output_audio_ms=claim.profile.max_output_audio_ms,
            sample_rate_hz=claim.profile.sample_rate_hz,
        )
        self._credit = claim.output_credit_samples
        self.consumed = 0
        self.sent = 0
        self._chunk_seq = 0
        self._progress = asyncio.Condition()

    async def acknowledge(self, consumed: int, credit: int) -> None:
        async with self._progress:
            if not self.consumed <= consumed <= self.sent:
                raise PcmInputError("sample_mismatch", "Invalid acknowledged output position.")
            if self._ceiling is None or not max(self._credit, consumed) <= credit <= self._ceiling:
                raise PcmInputError("credit_exceeded", "Invalid absolute output credit.")
            self.consumed = consumed
            self._credit = credit
            self._progress.notify_all()

    async def emit(self, start: int, pcm: bytes) -> None:
        count, trailing = divmod(len(pcm), 2)
        if start != self.sent or not count or trailing:
            raise SubmissionStoreError("Measured realtime TTS PCM is not contiguous.")
        end = start + count
        while self.sent < end:
            async with self._progress:
                await self._progress.wait_for(lambda: self.sent < self._credit)
                count = min(end - self.sent, self._credit - self.sent, self._max_frame_samples)
                offset = (self.sent - start) * 2
                frame = encode_pcm_output(
                    self._opening.stream_epoch,
                    self._chunk_seq,
                    self.sent,
                    pcm[offset : offset + count * 2],
                )
                # Output credit may arrive after cancellation, even for measured PCM.
                await self._events.send_pcm(
                    frame, authorize=partial(run_in_threadpool, self._ensure_active)
                )
                self.record_first_pcm(count)
                self.sent += count
                self._chunk_seq += 1

    def record_first_pcm(self, sample_count: int) -> None:
        frozen_at_ns = self.first_unit_frozen_at_ns
        if frozen_at_ns is None:
            return
        self.first_unit_frozen_at_ns = None
        _LOGGER.info(
            "realtime_tts_first_pcm %s",
            json.dumps(
                {
                    "operation_id": self._opening.operation_id,
                    "attempt_id": self._opening.attempt_id,
                    "submit_intent_id": self._opening.submit_intent_id,
                    "stream_epoch": self._opening.stream_epoch,
                    "outcome": "written" if sample_count else "no_confirmed_write",
                    "latency_ns": monotonic_ns() - frozen_at_ns if sample_count else None,
                    "frame_samples": sample_count,
                },
                separators=(",", ":"),
            ),
        )

    async def drain(self) -> int:
        async with self._progress:
            await self._progress.wait_for(lambda: self.consumed == self.sent)
            return self.consumed


class _TextStream:
    def __init__(
        self,
        claim: RealtimeTtsClaim,
        proposed: StreamOpen,
        events: StreamEvents,
        processor: RealtimeTtsStreamProcessor,
    ) -> None:
        self._claim = claim
        self._events = events
        self._processor = processor
        self._input_seq = proposed["seq"]
        self._checkpoint = RealtimeTtsTextAck.initial(claim.input_credit_codepoints)
        self._pending_text = ""
        self._units: asyncio.Queue[tuple[int, str] | None] = asyncio.Queue()
        self._output = _PcmOutput(claim, events, partial(processor.ensure_active, claim))

    async def _process(self) -> None:
        while (unit := await self._units.get()) is not None:
            text_seq, text = unit
            await self._processor.synthesize(
                self._claim, text_seq=text_seq, text=text, on_pcm=self._output.emit
            )
        end_sample = await self._output.drain()
        if end_sample:
            await run_in_threadpool(
                self._processor.complete_delivery,
                self._claim,
                text_seq=self._checkpoint.text_seq,
                end_sample=end_sample,
            )

    def _accept_text(self, command: RealtimeTtsTextCommand) -> tuple[RealtimeTtsTextReceipt, int]:
        receipt = self._processor.accept_text(self._claim, command)
        return receipt, monotonic_ns()

    async def _text(self, command: RealtimeTtsTextCommand) -> None:
        receipt, accepted_at_ns = await run_in_threadpool(self._accept_text, command)
        ack = receipt.ack
        if not receipt.replayed and self._checkpoint.committed == 0 and ack.committed > 0:
            self._output.first_unit_frozen_at_ns = accepted_at_ns
        await self._events.send(
            "stream.text.ack",
            attempt_id=self._claim.opening.attempt_id,
            accepted_through_text_seq=ack.text_seq,
            accepted_through_codepoint=ack.accepted,
            committed_through_codepoint=ack.committed,
            credit_through_codepoint=ack.credit,
            finished=ack.finished,
        )
        if receipt.replayed:
            return
        self._pending_text += command.text
        committed = ack.committed - self._checkpoint.committed
        if committed:
            self._units.put_nowait((ack.text_seq, self._pending_text[:committed]))
            self._pending_text = self._pending_text[committed:]
        self._checkpoint = ack
        if ack.finished:
            self._units.put_nowait(None)

    async def _handle(self, message: Message) -> None:
        if message["type"] == "websocket.disconnect":
            raise WebSocketDisconnect(message["code"])
        if message.get("bytes") is not None:
            await self._events.error(
                "input_kind_mismatch", "The TTS stream only accepts text input."
            )
            return
        try:
            event = parse_control(message, self._events.limit)
        except ValueError, RecursionError:
            await self._events.error("invalid_envelope", "Invalid realtime TTS control.")
            return
        opening = self._claim.opening
        if (
            event["stream_id"] != opening.stream_id
            or event["stream_epoch"] != opening.stream_epoch
            or event.get("operation_id") != opening.operation_id
            or ("attempt_id" in event and event["attempt_id"] != opening.attempt_id)
        ):
            await self._events.error("stale_epoch", "Control does not match the active stream.")
            return
        if event["seq"] <= self._input_seq:
            await self._events.error("chunk_gap", "The control sequence did not advance.")
            return
        self._input_seq = event["seq"]
        match event["type"]:
            case "stream.text.append":
                await self._text(
                    RealtimeTtsTextCommand(
                        event["type"], event["text_seq"], event["offset_codepoints"], event["text"]
                    )
                )
            case "stream.text.commit":
                await self._text(
                    RealtimeTtsTextCommand(
                        event["type"], event["text_seq"], event["through_codepoint"]
                    )
                )
            case "stream.text.finish":
                await self._text(
                    RealtimeTtsTextCommand(
                        event["type"], event["text_seq"], event["final_codepoint"]
                    )
                )
            case "stream.output.ack":
                await self._output.acknowledge(
                    event["consumed_through_sample"], event["credit_samples"]
                )
            case "stream.heartbeat":
                await self._events.send(
                    "stream.heartbeat", input_watermark=0, output_watermark=self._output.sent
                )
            case "stream.close":
                if event["mode"] != "drain" or not self._checkpoint.finished:
                    raise _TtsStreamAbortedError
            case _:
                await self._events.error(
                    "input_kind_mismatch", "Control is not enabled in text mode."
                )

    async def serve(self, socket: WebSocket, receive: asyncio.Task[Message]) -> None:
        worker = asyncio.create_task(self._process())
        try:
            while True:
                await asyncio.wait((receive, worker), return_when=asyncio.FIRST_COMPLETED)
                if worker.done():
                    worker.result()
                    return
                try:
                    await self._handle(receive.result())
                except (RealtimeTtsTextError, PcmInputError) as error:
                    await self._events.error(error.code, str(error))
                receive = asyncio.create_task(socket.receive())
        finally:
            worker.cancel()
            receive.cancel()
            self._output.record_first_pcm(0)
            await asyncio.gather(worker, receive, return_exceptions=True)


async def serve_realtime_tts(
    socket: WebSocket,
    opening: RealtimeStreamIdentity,
    proposed: StreamOpen,
    processor: RealtimeTtsStreamProcessor,
    events: StreamEvents,
) -> None:
    receive = asyncio.create_task(socket.receive())
    try:
        output = proposed.get("output")
        if output is None:
            raise RealtimePcmFormatError("A text stream requires an admitted PCM output format.")
        claim = await run_in_threadpool(
            processor.claim,
            opening,
            pcm_sample_rate_hz=output["sample_rate_hz"],
            input_credit_codepoints=proposed["input_credit_codepoints"],
            max_message_bytes=proposed["max_message_bytes"],
        )
        if receive.done():
            message = receive.result()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(message["code"])
            raise PrematureInputError
        events.limit = claim.max_message_bytes
        duration = min(
            (claim.request.identity.deadline_at - claim.claimed_at).total_seconds(),
            claim.profile.max_session_duration_ms / 1000,
        )
        async with asyncio.timeout(duration):
            await events.send(
                "stream.opened",
                attempt_id=opening.attempt_id,
                submit_intent_id=opening.submit_intent_id,
                fencing_token=opening.fencing_token,
                input_credit_samples=0,
                output_credit_samples=claim.output_credit_samples,
                max_message_bytes=events.limit,
                input_kind="text",
                input_credit_codepoints=claim.input_credit_codepoints,
            )
            await _TextStream(claim, proposed, events, processor).serve(socket, receive)
        # A normal WebSocket close only acknowledges drained media transport.
        await socket.close(code=1000)
    except WebSocketDisconnect:
        return
    except _TtsStreamAbortedError:
        if (
            socket.client_state is WebSocketState.CONNECTED
            and socket.application_state is WebSocketState.CONNECTED
        ):
            # The peer can close the transport before receiving our close frame.
            with suppress(WebSocketDisconnect):
                await socket.close(code=1008)
    except PrematureInputError:
        await socket.close(code=1002)
    except RealtimeStreamNotFoundError:
        await deny(events, socket, "execution_not_found", "The prepared stream is unavailable.")
    except RealtimePcmFormatError:
        await deny(events, socket, "unsupported_format", "The PCM format is not admitted.")
    except ExecutionRejectedError:
        await deny(events, socket, "execution_fenced", "The stream authority refused execution.")
    except SubmissionOutcomeUnknownError, SubmissionStoreError:
        if socket.client_state is WebSocketState.CONNECTED:
            await events.error(
                "cleanup_unknown", "The original stream outcome requires reconciliation."
            )
            await socket.close(code=1011)
    except Exception:
        if socket.client_state is WebSocketState.CONNECTED:
            await events.error("adapter_failure", "The realtime TTS processor is unavailable.")
            await socket.close(code=1011)
    finally:
        receive.cancel()
        await asyncio.gather(receive, return_exceptions=True)
