"""Process one bounded ASR segment under a claimed realtime execution."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Protocol

from speechnexus_gateway.application.realtime_asr_segments import RealtimeAsrSegmentDispatch
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamClaim


@dataclass(frozen=True, slots=True)
class RealtimeAsrSegment:
    segment_seq: int
    start_sample: int
    end_sample: int
    sample_rate_hz: int
    pcm: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class RealtimeAsrCompletedSegment:
    """In-memory text from the native response whose exact terminal was recorded."""

    dispatch: RealtimeAsrSegmentDispatch
    text: str = field(repr=False)


class RealtimeAsrSegmentProcessor(Protocol):
    async def transcribe(
        self, segment: RealtimeAsrSegment, *, on_preview: Callable[[str], Awaitable[None]]
    ) -> str | RealtimeAsrCompletedSegment:
        """Return verified native text, awaiting each provisional result in order.

        A native implementation must persist dispatch intent before external work,
        and recover or stop that original work across disconnect. Closing the
        context alone is never evidence of engine termination.
        """
        ...


# Entering the context allocates the per-stream processor and confirms readiness.
type RealtimeAsrProcessorFactory = Callable[
    [RealtimeStreamClaim], AbstractAsyncContextManager[RealtimeAsrSegmentProcessor]
]
