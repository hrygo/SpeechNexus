"""Open identity and durable receipt for one realtime transport owner."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from speechnexus_gateway.domain.submission import (
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    SubmissionIntent,
    SubmissionStoreError,
    SubmitRequest,
    derived_output_stream_id,
    hard_output_ceiling_samples,
)

ASR_REALTIME_POOL_ID: Final = "asr-realtime"
TTS_REALTIME_POOL_ID: Final = "tts-realtime"
TTS_REALTIME_TASK: Final = "tts_realtime"
_SHA256_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

type RealtimeAsrStageRole = Literal["asr_preview", "asr_review"]


def realtime_execution_pool(
    intent: SubmissionIntent,
    is_realtime_tts: Callable[[SubmissionIntent], bool] | None,
) -> str | None:
    """Classify an original intent by its reserved pool and admitted TTS connection."""
    pool = intent.identity.pool_id
    if pool == ASR_REALTIME_POOL_ID:
        return pool
    if pool == TTS_REALTIME_POOL_ID and is_realtime_tts is not None and is_realtime_tts(intent):
        return pool
    return None


class RealtimeStreamNotFoundError(SubmissionStoreError):
    """No original prepared submission exists."""


class RealtimePcmFormatError(InvalidExecutionRequestError):
    """The proposed wire format disagrees with the original admission."""


class RealtimeStreamDrainingError(GatewayBarrierFencedError):
    """A durable drain stopped new media while an accepted ASR result may finish."""


def require_realtime_stream_epoch(epoch: int) -> None:
    if type(epoch) is not int or not 1 <= epoch <= 0xFFFF_FFFF:
        raise InvalidExecutionRequestError("stream epoch must fit the positive SNX1 epoch range")


def realtime_submit_stream(request: SubmitRequest) -> tuple[str, int]:
    """Check the lane and its private wire shape, returning the only admitted input stream."""
    identity, command = request.identity, request.command
    if not isinstance(command, dict):
        raise InvalidExecutionRequestError("stream preparation requires a realtime stage")
    if identity.pool_id == ASR_REALTIME_POOL_ID:
        if (
            command.get("kind") != "asr"
            or command.get("task_kind") != "asr_realtime"
            or command.get("stage_role") not in ("asr_preview", "asr_review")
            or identity.voice_revision_id is not None
            or identity.max_output_audio_ms is not None
            or identity.sample_rate_hz is not None
            or request.output_stream_id is not None
        ):
            raise InvalidExecutionRequestError("invalid realtime ASR stage")
        source = command.get("audio")
    elif identity.pool_id == TTS_REALTIME_POOL_ID:
        resources = command.get("resources")
        lease_suffix = identity.lease_id.removeprefix("lease-")
        if (
            command.get("kind") != "tts"
            or not requests_realtime_tts(command)
            or command.get("stage_role") != "tts_talker"
            or command.get("text") is not None
            or not isinstance(resources, dict)
            or resources.get("voice_kind") != "builtin"
            or not isinstance(resources.get("voice"), dict)
            or resources.get("voice_material") is not None
            or identity.voice_revision_id is None
            or identity.max_output_audio_ms is None
            or identity.sample_rate_hz is None
            or not lease_suffix
            or lease_suffix == identity.lease_id
            or identity.submit_intent_id != "submit-" + lease_suffix
            or request.output_stream_id
            != derived_output_stream_id(identity.operation_id, identity.attempt_id)
        ):
            raise InvalidExecutionRequestError("invalid builtin voice realtime TTS stage")
        source = command.get("text_stream")
    else:
        raise InvalidExecutionRequestError("stream preparation requires a realtime pool")
    if not isinstance(source, dict):
        raise InvalidExecutionRequestError("realtime preparation requires a stream source")
    stream_id = source.get("stream_id")
    epoch = source.get("stream_epoch")
    if not isinstance(stream_id, str) or not isinstance(epoch, int):
        raise InvalidExecutionRequestError("realtime preparation requires a stream identity")
    require_realtime_stream_epoch(epoch)
    return stream_id, epoch


def requests_realtime_tts(command: object) -> bool:
    """Route every stated realtime TTS command through its private preparation."""
    return isinstance(command, dict) and command.get("task_kind") == TTS_REALTIME_TASK


@dataclass(frozen=True, slots=True)
class RealtimeStreamIdentity:
    submit_intent_id: str
    operation_id: str
    attempt_id: str
    stream_id: str
    stream_epoch: int
    fencing_token: int

    def __post_init__(self) -> None:
        require_realtime_stream_epoch(self.stream_epoch)
        if type(self.fencing_token) is not int or self.fencing_token < 1:
            raise InvalidExecutionRequestError("stream fencing token must be a positive integer")


@dataclass(frozen=True, slots=True)
class RealtimePcmAdmission:
    """Media bounds and stage role projected from the original admitted connection."""

    stage_role: RealtimeAsrStageRole
    encoding: str
    sample_rate_hz: int
    channels: int
    input_credit_samples: int
    max_message_bytes: int
    max_input_chunk_ms: int
    max_segment_ms: int
    max_session_duration_ms: int

    def __post_init__(self) -> None:
        if (
            self.stage_role not in ("asr_preview", "asr_review")
            or self.encoding != "pcm_s16le"
            or type(self.channels) is not int
            or self.channels != 1
            or type(self.sample_rate_hz) is not int
            or self.sample_rate_hz not in (16_000, 24_000, 48_000)
            or any(
                type(bound) is not int or bound <= 0
                for bound in (
                    self.input_credit_samples,
                    self.max_message_bytes,
                    self.max_input_chunk_ms,
                    self.max_segment_ms,
                    self.max_session_duration_ms,
                )
            )
            or not 1024 <= self.max_message_bytes <= 1_048_576
        ):
            raise ValueError("Invalid admitted realtime PCM profile")

    def samples(self, duration_ms: int) -> int:
        return duration_ms * self.sample_rate_hz // 1000


@dataclass(frozen=True, slots=True)
class RealtimeStreamClaim:
    """The one persisted transport claim and its frozen stage request."""

    request: SubmitRequest
    claimed_at: datetime
    pcm: RealtimePcmAdmission
    opening: RealtimeStreamIdentity

    @property
    def preview_interval_samples(self) -> int | None:
        """Return the minimum new PCM between prefix requests on the preview lease."""
        if self.pcm.stage_role != "asr_preview":
            return None
        command = self.request.command
        parameters = command.get("parameters") if isinstance(command, dict) else None
        interval_ms = (
            parameters.get("preview_interval_ms") if isinstance(parameters, dict) else None
        )
        if type(interval_ms) is not int or not 0 < interval_ms <= self.pcm.max_segment_ms:
            raise InvalidExecutionRequestError("invalid admitted ASR preview interval")
        return self.pcm.samples(interval_ms)


@dataclass(frozen=True, slots=True)
class RealtimeTtsQualificationText:
    """The only text events permitted on a private qualification stream."""

    append_digest: str
    terminal_digest: str
    terminal_kind: Literal["stream.text.commit", "stream.text.finish"]

    def __post_init__(self) -> None:
        if (
            self.terminal_kind not in ("stream.text.commit", "stream.text.finish")
            or self.append_digest == self.terminal_digest
            or any(
                not isinstance(value, str) or _SHA256_DIGEST.fullmatch(value) is None
                for value in (self.append_digest, self.terminal_digest)
            )
        ):
            raise ValueError("Invalid realtime TTS qualification text authority")


@dataclass(frozen=True, slots=True)
class RealtimeTtsAdmission:
    """Media bounds and command digest fixed in the original realtime TTS admission."""

    sample_rate_hz: int
    max_output_audio_ms: int
    max_message_bytes: int
    max_session_duration_ms: int
    input_credit_codepoints: int
    output_credit_samples: int
    voice_revision_id: str
    gateway_policy_digest: str
    command_digest: str
    qualification_text: RealtimeTtsQualificationText | None = None

    def __post_init__(self) -> None:
        if (
            any(
                type(bound) is not int or bound <= 0
                for bound in (
                    self.sample_rate_hz,
                    self.max_output_audio_ms,
                    self.max_message_bytes,
                    self.max_session_duration_ms,
                    self.input_credit_codepoints,
                    self.output_credit_samples,
                )
            )
            or not 1024 <= self.max_message_bytes <= 1_048_576
            or not isinstance(self.voice_revision_id, str)
            or not self.voice_revision_id
            or any(
                not isinstance(value, str) or _SHA256_DIGEST.fullmatch(value) is None
                for value in (self.gateway_policy_digest, self.command_digest)
            )
        ):
            raise ValueError("Invalid admitted realtime TTS profile")
        ceiling = hard_output_ceiling_samples(
            max_output_audio_ms=self.max_output_audio_ms, sample_rate_hz=self.sample_rate_hz
        )
        if ceiling is None or self.output_credit_samples > ceiling:
            raise ValueError("Realtime TTS credit exceeds the admitted audio ceiling")


@dataclass(frozen=True, slots=True)
class RealtimeTtsClaim:
    """The original TTS submit, durable attachment and initial transport credits."""

    request: SubmitRequest
    opening: RealtimeStreamIdentity
    claimed_at: datetime
    profile: RealtimeTtsAdmission
    input_credit_codepoints: int
    output_credit_samples: int
    max_message_bytes: int
