"""Encode and receive SNX1 frames on negotiated realtime mono PCM streams."""

from struct import Struct
from typing import Literal

from speechnexus_gateway.domain.realtime_stream import require_realtime_stream_epoch
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError

# contracts/internal/execution-stream.schema.json: x-speechnexus-binary-frame
_HEADER = Struct(">4sBBHIIQII")
_MAGIC = b"SNX1"
_VERSION = 1
_INPUT_PCM = 1
_OUTPUT_PCM = 2
_BYTES_PER_SAMPLE = 2


def pcm_message_bytes(sample_count: int) -> int:
    return _HEADER.size + sample_count * _BYTES_PER_SAMPLE


def encode_pcm_output(stream_epoch: int, chunk_seq: int, start_sample: int, pcm: bytes) -> bytes:
    sample_count, trailing_byte = divmod(len(pcm), _BYTES_PER_SAMPLE)
    if not sample_count or trailing_byte:
        raise ValueError("SNX1 output requires complete PCM16 mono samples")
    return (
        _HEADER.pack(
            _MAGIC,
            _VERSION,
            _OUTPUT_PCM,
            0,
            stream_epoch,
            chunk_seq,
            start_sample,
            sample_count,
            len(pcm),
        )
        + pcm
    )


def pcm_message_capacity(max_message_bytes: int) -> int:
    return (max_message_bytes - _HEADER.size) // _BYTES_PER_SAMPLE


type PcmInputErrorCode = Literal[
    "invalid_envelope", "stale_epoch", "credit_exceeded", "chunk_gap", "sample_mismatch"
]


class PcmInputError(ValueError):
    """A rejected frame, with the corresponding execution StreamError code."""

    def __init__(self, code: PcmInputErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class PcmInputClock:
    """Validate input PCM and track the next position within one stream epoch."""

    def __init__(self, *, stream_epoch: int, max_message_bytes: int) -> None:
        try:
            require_realtime_stream_epoch(stream_epoch)
        except InvalidExecutionRequestError as error:
            raise ValueError(str(error)) from None
        self._stream_epoch = stream_epoch
        self._max_message_bytes = max_message_bytes
        self._accepted_samples = 0
        self._next_chunk_seq = 0

    @property
    def accepted_samples(self) -> int:
        return self._accepted_samples

    @property
    def next_chunk_seq(self) -> int:
        return self._next_chunk_seq

    def accept(self, message: bytes, *, credit_samples: int) -> bytes:
        """Return PCM after validating the frame against the absolute sample credit."""
        if not _HEADER.size <= len(message) <= self._max_message_bytes:
            raise PcmInputError(
                "invalid_envelope", "PCM message size is outside the negotiated bounds"
            )

        (
            magic,
            version,
            frame_type,
            flags,
            stream_epoch,
            chunk_seq,
            start_sample,
            sample_count,
            payload_bytes,
        ) = _HEADER.unpack_from(message)
        if magic != _MAGIC or version != _VERSION or frame_type != _INPUT_PCM or flags != 0:
            raise PcmInputError("invalid_envelope", "Invalid SNX1 input PCM header")
        if stream_epoch != self._stream_epoch:
            raise PcmInputError("stale_epoch", "PCM frame does not match the active stream epoch")
        if payload_bytes != len(message) - _HEADER.size:
            raise PcmInputError("invalid_envelope", "PCM payload length does not match the frame")
        if sample_count == 0 or payload_bytes != sample_count * _BYTES_PER_SAMPLE:
            raise PcmInputError(
                "sample_mismatch", "PCM payload does not match the mono sample count"
            )
        if chunk_seq != self._next_chunk_seq:
            raise PcmInputError("chunk_gap", "PCM chunk sequence is not contiguous")
        if start_sample != self._accepted_samples:
            raise PcmInputError("sample_mismatch", "PCM sample position is not contiguous")

        end_sample = start_sample + sample_count
        if end_sample > credit_samples:
            raise PcmInputError("credit_exceeded", "PCM frame exceeds the absolute sample credit")

        pcm = message[_HEADER.size :]
        self._accepted_samples = end_sample
        self._next_chunk_seq += 1
        return pcm
