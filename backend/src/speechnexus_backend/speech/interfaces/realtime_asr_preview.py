"""Relay the open public ASR buffer over its admitted private preview stream."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from time import monotonic_ns

from speechnexus_contracts.execution_stream_models import (
    ExecutionStreamControlEvent,
    StreamAsrPreview,
)

from speechnexus_backend.speech.application.realtime_public_stream import (
    RealtimeAsrPreviewStream,
    RealtimePublicStreamError,
)
from speechnexus_backend.speech.interfaces.realtime_asr_input import PCM_BYTES_PER_SAMPLE

_LOGGER = logging.getLogger("uvicorn.error.speechnexus.realtime_asr")


class RealtimeAsrPreviewRelay:
    """Keep one ordered private reader and use the same absolute PCM clock as the client."""

    def __init__(
        self,
        execution: RealtimeAsrPreviewStream,
        *,
        session_id: str,
        min_window_samples: int,
        publish: Callable[[StreamAsrPreview], Awaitable[bool]],
    ) -> None:
        self._execution = execution
        self._publish = publish
        self._min_window_samples = min_window_samples
        opened = execution.opened
        self._sample_identity = {
            "session_id": session_id,
            "operation_id": opened["operation_id"],
            "attempt_id": opened["attempt_id"],
            "stream_epoch": opened["stream_epoch"],
            "submit_intent_id": opened["submit_intent_id"],
        }
        self._credit_end = opened["input_credit_samples"]
        self._accepted = 0
        self._chunk_seq = 0
        self._revision = 0
        self._segment_start = 0
        self._preview_end = 0
        self._first_window_at_ns: int | None = None
        self.segment_seq = 0
        self.pending: asyncio.Task[ExecutionStreamControlEvent] | None = None
        if (
            min_window_samples <= 0
            or self._credit_end <= 0
            or execution.max_pcm_chunk_bytes < PCM_BYTES_PER_SAMPLE
        ):
            raise RealtimePublicStreamError("Gateway did not grant ASR preview input")

    def start(self) -> None:
        self.pending = asyncio.create_task(self._execution.receive())

    async def stop(self) -> None:
        self._record_first_preview(0)
        if self.pending is not None:
            self.pending.cancel()
            await asyncio.gather(self.pending, return_exceptions=True)
            self.pending = None

    async def append(self, pcm: bytes, start_sample: int) -> None:
        if start_sample != self._accepted:
            raise RealtimePublicStreamError("ASR preview input does not match the public PCM clock")
        end_sample = start_sample + len(pcm) // PCM_BYTES_PER_SAMPLE
        window_end = self._segment_start + self._min_window_samples
        if start_sample < window_end <= end_sample:
            # The public PCM buffer has accepted the frame; count private send and inference.
            self._first_window_at_ns = monotonic_ns()
        while self._accepted < end_sample:
            remaining = min(end_sample, self._credit_end) - self._accepted
            if remaining <= 0:
                raise RealtimePublicStreamError("Gateway exhausted ASR preview credit")
            offset = (self._accepted - start_sample) * PCM_BYTES_PER_SAMPLE
            size = min(remaining * PCM_BYTES_PER_SAMPLE, self._execution.max_pcm_chunk_bytes)
            size -= size % PCM_BYTES_PER_SAMPLE
            await self._execution.send_pcm(
                pcm[offset : offset + size], start_sample=self._accepted, chunk_seq=self._chunk_seq
            )
            self._chunk_seq += 1
            await self._ack(self._accepted + size // PCM_BYTES_PER_SAMPLE)

    async def reset(self, through_sample: int) -> None:
        if through_sample != self._accepted:
            raise RealtimePublicStreamError("ASR preview reset does not match accepted PCM")
        self._record_first_preview(0)
        retiring = self.segment_seq
        self.segment_seq += 1
        self._segment_start = self._preview_end = through_sample
        self._revision = 0
        await self._execution.reset_preview(retiring, through_sample)
        await self._ack(through_sample)

    async def _ack(self, through_sample: int) -> None:
        while not await self.read_event(ack_through=through_sample):
            pass

    async def read_event(self, *, ack_through: int | None = None) -> bool:
        pending = self.pending
        if pending is None:
            raise RealtimePublicStreamError("ASR preview receiver is unavailable")
        event = await pending
        self.start()
        if event["type"] == "stream.input.ack":
            accepted = event["accepted_through_sample"]
            credit = event["credit_samples"]
            if accepted != ack_through or credit < max(accepted, self._credit_end):
                raise RealtimePublicStreamError("Inconsistent ASR preview PCM acknowledgment")
            self._accepted, self._credit_end = accepted, credit
            return True
        if event["type"] != "stream.asr.preview":
            raise RealtimePublicStreamError("Unexpected ASR preview stage result")
        if event["segment_seq"] < self.segment_seq:
            return False
        span = event["sample_span"]
        if (
            event["segment_seq"] != self.segment_seq
            or span["start"] != self._segment_start
            or not self._preview_end <= span["end"] <= self._accepted
            or span["end"] - span["start"] < self._min_window_samples
            or event["revision"] <= self._revision
            or not event["text"].strip()
        ):
            raise RealtimePublicStreamError("ASR preview does not match the current PCM prefix")
        self._preview_end = span["end"]
        self._revision = event["revision"]
        if await self._publish(event):
            self._record_first_preview(span["end"] - span["start"])
        return False

    def _record_first_preview(self, preview_samples: int) -> None:
        accepted_at_ns = self._first_window_at_ns
        if accepted_at_ns is None:
            return
        self._first_window_at_ns = None
        _LOGGER.info(
            "realtime_asr_first_preview %s",
            json.dumps(
                {
                    **self._sample_identity,
                    "segment_seq": self.segment_seq,
                    "window_samples": self._min_window_samples,
                    "outcome": "written" if preview_samples else "no_confirmed_write",
                    "latency_ns": monotonic_ns() - accepted_at_ns if preview_samples else None,
                    "preview_samples": preview_samples,
                },
                separators=(",", ":"),
            ),
        )
