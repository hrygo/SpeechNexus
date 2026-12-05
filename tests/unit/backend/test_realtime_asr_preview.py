"""Preview sampling follows the public PCM window and confirmed output."""

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import cast

import pytest
from speechnexus_contracts.execution_stream_models import (
    ExecutionStreamControlEvent,
    StreamAsrPreview,
)

from speechnexus_backend.speech.application.realtime_public_stream import RealtimeAsrPreviewStream
from speechnexus_backend.speech.interfaces import realtime_asr_preview


async def test_first_preview_sampling_ignores_short_input_and_counts_unwritten_windows(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    now = 100
    monkeypatch.setattr(realtime_asr_preview, "monotonic_ns", lambda: now)
    caplog.set_level(logging.INFO, logger="uvicorn.error.speechnexus.realtime_asr")
    inbound: asyncio.Queue[ExecutionStreamControlEvent] = asyncio.Queue()
    published: list[StreamAsrPreview] = []

    def put(event: dict[str, object]) -> None:
        inbound.put_nowait(cast(ExecutionStreamControlEvent, event))

    def ack(through: int) -> None:
        put(
            {
                "type": "stream.input.ack",
                "accepted_through_sample": through,
                "credit_samples": 100,
            }
        )

    async def send_pcm(pcm: bytes, *, start_sample: int, chunk_seq: int) -> None:
        assert chunk_seq >= 0
        ack(start_sample + len(pcm) // 2)

    async def reset_preview(segment_seq: int, through_sample: int) -> None:
        assert segment_seq >= 0
        ack(through_sample)

    async def publish(event: StreamAsrPreview) -> bool:
        nonlocal now
        published.append(event)
        now += 85
        return True

    def preview(seq: int, revision: int, start: int, end: int) -> None:
        put(
            {
                "type": "stream.asr.preview",
                "segment_seq": seq,
                "revision": revision,
                "sample_span": {"start": start, "end": end},
                "text": "synthetic hypothesis",
            }
        )

    port = SimpleNamespace(
        opened={
            "operation_id": "operation-original",
            "attempt_id": "attempt-original",
            "stream_epoch": 1,
            "submit_intent_id": "submit-preview",
            "input_credit_samples": 100,
        },
        max_pcm_chunk_bytes=8,
        send_pcm=send_pcm,
        reset_preview=reset_preview,
        receive=inbound.get,
    )
    relay = realtime_asr_preview.RealtimeAsrPreviewRelay(
        cast(RealtimeAsrPreviewStream, port),
        session_id="session-original",
        min_window_samples=4,
        publish=publish,
    )
    relay.start()
    try:
        await relay.append(b"\x01\x00" * 2, 0)
        await relay.reset(2)
        assert not caplog.messages

        await relay.append(b"\x01\x00" * 2, 2)
        now = 125
        await relay.append(b"\x01\x00" * 2, 4)
        assert not caplog.messages
        preview(1, 1, 2, 6)
        await relay.read_event()
        preview(1, 2, 2, 6)
        await relay.read_event()
        await relay.reset(6)

        await relay.append(b"\x05\x00" * 4, 6)
        preview(1, 3, 2, 6)
        await relay.read_event()
        assert [event["revision"] for event in published] == [1, 2]
    finally:
        await relay.stop()

    observations = [
        json.loads(message.removeprefix("realtime_asr_first_preview "))
        for message in caplog.messages
    ]
    assert observations == [
        {
            "session_id": "session-original",
            "operation_id": "operation-original",
            "attempt_id": "attempt-original",
            "stream_epoch": 1,
            "submit_intent_id": "submit-preview",
            "segment_seq": 1,
            "window_samples": 4,
            "outcome": "written",
            "latency_ns": 85,
            "preview_samples": 4,
        },
        {
            "session_id": "session-original",
            "operation_id": "operation-original",
            "attempt_id": "attempt-original",
            "stream_epoch": 1,
            "submit_intent_id": "submit-preview",
            "segment_seq": 2,
            "window_samples": 4,
            "outcome": "no_confirmed_write",
            "latency_ns": None,
            "preview_samples": 0,
        },
    ]
