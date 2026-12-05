"""Bounded PCM input and chronological segment commits for realtime ASR."""

from speechnexus_gateway.application.execution_pcm import (
    _BYTES_PER_SAMPLE,
    PcmInputClock,
    PcmInputError,
)


class RealtimeAsrPcm:
    """Retain PCM for one epoch and freeze one segment at a time."""

    def __init__(
        self,
        *,
        stream_epoch: int,
        max_message_bytes: int,
        proposed_credit_samples: int,
        buffer_capacity_samples: int,
        max_segment_samples: int,
        max_total_samples: int,
    ) -> None:
        if proposed_credit_samples < 0:
            raise ValueError("Proposed PCM credit must be nonnegative")
        if min(buffer_capacity_samples, max_segment_samples, max_total_samples) <= 0:
            raise ValueError("PCM capacity and admitted limits must be positive")

        self._clock = PcmInputClock(stream_epoch=stream_epoch, max_message_bytes=max_message_bytes)
        self._credit_window_samples = proposed_credit_samples
        self._buffer_capacity_samples = buffer_capacity_samples
        self._max_segment_samples = max_segment_samples
        self._max_total_samples = max_total_samples
        self._buffer = bytearray()
        self._buffer_start_sample = 0
        self._next_segment_seq = 0
        self._pending_end_sample: int | None = None

    @property
    def accepted_samples(self) -> int:
        return self._clock.accepted_samples

    @property
    def buffer_start_sample(self) -> int:
        return self._buffer_start_sample

    @property
    def credit_samples(self) -> int:
        """Absolute sample end available to advertise in opened or input ack."""
        return min(
            self.accepted_samples + self._credit_window_samples,
            self._buffer_start_sample + self._buffer_capacity_samples,
            self._max_total_samples,
        )

    def accept(self, message: bytes) -> None:
        """Validate and buffer a frame before the caller acknowledges it."""
        pcm = self._clock.accept(message, credit_samples=self.credit_samples)
        self._buffer.extend(pcm)

    def snapshot_prefix(self) -> bytes:
        return bytes(self._buffer)

    def discard_prefix(self, through_sample: int) -> None:
        """Release the open prefix while retaining the absolute input clock."""
        if self._pending_end_sample is not None or through_sample != self.accepted_samples:
            raise PcmInputError("sample_mismatch", "Reset must match the accepted PCM watermark")
        self._buffer.clear()
        self._buffer_start_sample = through_sample

    def commit(self, segment_seq: int, start_sample: int, end_sample: int) -> bytes:
        """Freeze a buffered range after the caller has acknowledged the accepted input."""
        if any(type(value) is not int for value in (segment_seq, start_sample, end_sample)):
            raise PcmInputError("invalid_envelope", "ASR segment coordinates must be integers")
        if segment_seq != self._next_segment_seq:
            raise PcmInputError("chunk_gap", "ASR segment sequence is not contiguous")
        if self._pending_end_sample is not None:
            raise PcmInputError("invalid_envelope", "An ASR segment is already pending")
        if not self._buffer_start_sample <= start_sample < end_sample <= self.accepted_samples:
            raise PcmInputError("sample_mismatch", "ASR segment range is outside buffered PCM")
        if end_sample - start_sample > self._max_segment_samples:
            raise PcmInputError("sample_mismatch", "ASR segment exceeds the admitted limit")

        start_byte = (start_sample - self._buffer_start_sample) * _BYTES_PER_SAMPLE
        end_byte = (end_sample - self._buffer_start_sample) * _BYTES_PER_SAMPLE
        with memoryview(self._buffer) as buffered_pcm:
            pcm = bytes(buffered_pcm[start_byte:end_byte])
        self._pending_end_sample = end_sample
        self._next_segment_seq += 1
        return pcm

    def finish_segment(self) -> None:
        """Release the completed range and any skipped samples before it."""
        end_sample = self._pending_end_sample
        if end_sample is None:
            raise RuntimeError("No ASR segment is pending")

        released_bytes = (end_sample - self._buffer_start_sample) * _BYTES_PER_SAMPLE
        del self._buffer[:released_bytes]
        self._buffer_start_sample = end_sample
        self._pending_end_sample = None
