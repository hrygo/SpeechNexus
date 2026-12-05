"""Bounded public PCM input and sample positions for one realtime ASR connection."""

import base64
from dataclasses import dataclass, field

PCM_BYTES_PER_SAMPLE = 2


class RealtimeAsrInputError(ValueError):
    """A rejected input command leaves the active buffer and sample positions intact."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class RealtimeAsrPublicSegment:
    segment_seq: int
    start_sample: int
    end_sample: int
    pcm: bytes = field(repr=False)


class RealtimeAsrInput:
    def __init__(
        self,
        *,
        sample_rate_hz: int,
        max_input_chunk_ms: int,
        max_segment_ms: int,
        max_session_duration_ms: int,
        input_credit_samples: int,
    ) -> None:
        durations = (max_input_chunk_ms, max_segment_ms, max_session_duration_ms)
        if any(type(value) is not int or value <= 0 for value in (sample_rate_hz, *durations)):
            raise ValueError("PCM sample rate and durations must be positive integers")
        if type(input_credit_samples) is not int or input_credit_samples < 0:
            raise ValueError("PCM credit must be a nonnegative integer")
        self._max_chunk_samples, self._max_segment_samples, self._max_session_samples = (
            sample_rate_hz * duration // 1000 for duration in durations
        )
        if min(self._max_chunk_samples, self._max_segment_samples, self._max_session_samples) == 0:
            raise ValueError("PCM duration limits must allow at least one sample")
        self._max_encoded_chunk_bytes = 4 * (
            (self._max_chunk_samples * PCM_BYTES_PER_SAMPLE + 2) // 3
        )
        self._credit_window = input_credit_samples
        self._buffer = bytearray()
        self._accepted_through_sample = 0
        self._next_segment_seq = 0

    @property
    def accepted_through_sample(self) -> int:
        return self._accepted_through_sample

    @property
    def buffered_samples(self) -> int:
        return len(self._buffer) // PCM_BYTES_PER_SAMPLE

    @property
    def credit_samples(self) -> int:
        return min(
            self._credit_window,
            self._max_segment_samples - self.buffered_samples,
            self._max_session_samples - self.accepted_through_sample,
        )

    def append(self, audio: str) -> bytes:
        if len(audio) > self._max_encoded_chunk_bytes:
            raise RealtimeAsrInputError("realtime_chunk_limit")
        try:
            pcm = base64.b64decode(audio, validate=True)
        except ValueError:
            raise RealtimeAsrInputError("invalid_audio") from None
        if (
            not pcm
            or len(pcm) % PCM_BYTES_PER_SAMPLE
            or base64.b64encode(pcm).decode("ascii") != audio
        ):
            raise RealtimeAsrInputError("invalid_audio")
        samples = len(pcm) // PCM_BYTES_PER_SAMPLE
        if samples > self._max_chunk_samples:
            raise RealtimeAsrInputError("realtime_chunk_limit")
        if samples > self.credit_samples:
            raise RealtimeAsrInputError("realtime_backpressure")
        self._buffer.extend(pcm)
        self._accepted_through_sample += samples
        return pcm

    def clear(self) -> None:
        """Discard only open PCM, retaining the original public sample positions."""
        self._buffer.clear()

    def commit(self) -> RealtimeAsrPublicSegment:
        if not self._buffer:
            raise RealtimeAsrInputError("empty_audio_buffer")
        end_sample = self.accepted_through_sample
        segment = RealtimeAsrPublicSegment(
            self._next_segment_seq,
            end_sample - self.buffered_samples,
            end_sample,
            bytes(self._buffer),
        )
        self.clear()
        self._next_segment_seq += 1
        return segment
