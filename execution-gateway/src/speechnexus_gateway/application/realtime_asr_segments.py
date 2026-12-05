"""Durable send permission and terminal receipts for bounded realtime ASR segments."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from speechnexus_gateway.domain.asr import AsrPolicy
from speechnexus_gateway.domain.canonical import DIGEST_PREFIX, command_digest
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamClaim, RealtimeStreamIdentity
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError

_SHA256 = re.compile(r"sha256:[0-9a-f]{64}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_MAX_SAFE_INTEGER = 2**53 - 1


def realtime_asr_native_sample_count(wire_samples: int, sample_rate_hz: int) -> int:
    """Round a wire-clock segment up on the native 16 kHz sample clock."""
    return (wire_samples * 16_000 + sample_rate_hz - 1) // sample_rate_hz


def realtime_asr_request_id(submit_intent_id: str, segment_seq: int) -> str:
    """Derive one native correlation ID per segment of the original claimed submit."""
    digest = command_digest(["realtime-asr-segment/v1", submit_intent_id, segment_seq])
    return "rta-" + digest.removeprefix(DIGEST_PREFIX)


def realtime_asr_engine_request_id(native_request_id: str) -> str:
    """The engine's correlation ID for one native transcription request."""
    return "transcribe-" + native_request_id


@dataclass(frozen=True, slots=True)
class RealtimeAsrSegmentIntent:
    """The fixed native request parameters and identities without realtime audio content."""

    segment_seq: int
    start_sample: int
    end_sample: int
    sample_rate_hz: int
    wire_pcm_digest: str
    native_pcm_digest: str
    native_sample_count: int
    policy: AsrPolicy
    served_model: str

    def __post_init__(self) -> None:
        if (
            type(self.segment_seq) is not int
            or not 0 <= self.segment_seq <= 0xFFFF_FFFF
            or type(self.start_sample) is not int
            or type(self.end_sample) is not int
            or not 0 <= self.start_sample < self.end_sample <= _MAX_SAFE_INTEGER
            or type(self.sample_rate_hz) is not int
            or self.sample_rate_hz not in (16_000, 24_000, 48_000)
            or type(self.native_sample_count) is not int
            or not 1 <= self.native_sample_count <= 480_000
            or not all(
                type(digest) is str and _SHA256.fullmatch(digest)
                for digest in (self.wire_pcm_digest, self.native_pcm_digest)
            )
            or not isinstance(self.policy, AsrPolicy)
            or self.policy.prompt
            or type(self.served_model) is not str
            or _MODEL.fullmatch(self.served_model) is None
        ):
            raise InvalidExecutionRequestError("invalid realtime ASR native segment intent")


@dataclass(frozen=True, slots=True)
class RealtimeAsrSegmentDispatch:
    """Only the invocation that received the commit may use this send permission."""

    opening: RealtimeStreamIdentity
    submit_request_digest: str
    intent: RealtimeAsrSegmentIntent
    recorded_at: datetime

    @property
    def request_id(self) -> str:
        return realtime_asr_request_id(self.opening.submit_intent_id, self.intent.segment_seq)

    @property
    def engine_request_id(self) -> str:
        return realtime_asr_engine_request_id(self.request_id)


class RealtimeAsrSegmentLedger(Protocol):
    def begin_realtime_asr_segment(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeStreamClaim,
        intent: RealtimeAsrSegmentIntent,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> RealtimeAsrSegmentDispatch:
        """Append the original send intent once. A replay cannot acquire permission."""
        ...

    def record_realtime_asr_segment_terminal(
        self,
        dispatch: RealtimeAsrSegmentDispatch,
        *,
        engine_request_id: str,
        policy_digest: str,
        gateway_id: str,
        host_node_id: str,
    ) -> None:
        """Append only the matching validated native response. Exact replays are harmless."""
        ...
