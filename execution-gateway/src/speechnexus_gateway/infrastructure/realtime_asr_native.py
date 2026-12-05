"""Convert one bounded PCM range for an authorized native ASR stage."""

import asyncio
import hashlib
import math
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field

import av
import numpy as np
from speechnexus_contracts.execution import parse

from speechnexus_gateway.application.realtime_asr_processing import RealtimeAsrSegment
from speechnexus_gateway.application.realtime_asr_segments import realtime_asr_native_sample_count
from speechnexus_gateway.domain.asr import (
    AsrAudio,
    AsrCallError,
    AsrFailure,
    AsrPolicy,
    AsrText,
    RealtimeAsrExecutionTarget,
)
from speechnexus_gateway.domain.canonical import DIGEST_PREFIX, command_digest
from speechnexus_gateway.domain.realtime_stream import RealtimeAsrStageRole
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError, SubmitRequest
from speechnexus_gateway.infrastructure.vllm_asr import VllmAsrRecognizer

_NATIVE_RATE = 16_000


@dataclass(frozen=True, slots=True)
class PreparedRealtimeAsr:
    policy: AsrPolicy
    pcm16: bytes = field(repr=False)
    pcm_digest: str
    served_model: str = field(repr=False)

    @property
    def sample_count(self) -> int:
        return len(self.pcm16) // 2


def _resample(pcm: bytes, sample_rate_hz: int) -> bytes:
    source = np.frombuffer(pcm, dtype="<i2")
    # An edge extension supplies the filter lookahead even for a one-sample commit.
    # Only the synthetic tail is dropped. Round up to cover the original final sample.
    covered_samples = realtime_asr_native_sample_count(len(source), sample_rate_hz)
    extended = np.pad(source, (0, sample_rate_hz // 100), mode="edge")
    frame = av.AudioFrame.from_ndarray(
        extended.astype(np.int16, copy=False).reshape(1, -1), format="s16", layout="mono"
    )
    frame.sample_rate = sample_rate_hz
    resampler = av.AudioResampler(format="s16", layout="mono", rate=_NATIVE_RATE, threads=1)
    converted = resampler.resample(frame) + resampler.resample(None)
    if sum(block.samples for block in converted) < covered_samples:
        raise ValueError("PCM conversion did not cover the committed range")
    samples = np.concatenate([block.to_ndarray().reshape(-1) for block in converted])
    return samples[:covered_samples].astype("<i2", copy=False).tobytes()


class RealtimeAsrNative:
    """Use only the configured native ASR generation, after the caller authorizes a send."""

    def __init__(
        self, recognizer: VllmAsrRecognizer, *, stage_role: RealtimeAsrStageRole = "asr_review"
    ) -> None:
        self._recognizer = recognizer
        self._stage_role = stage_role

    def validate_request(self, request: SubmitRequest) -> None:
        """Validate the frozen command and configured generation without a network request."""
        self._resolve(request)

    def _resolve(self, request: SubmitRequest) -> tuple[AsrPolicy, int]:
        identity = request.identity
        try:
            wire = request.effective_request
            if (
                not isinstance(wire, dict)
                or command_digest(request.command) != identity.command_digest
            ):
                raise ValueError
            command = parse("SubmitExecutionRequest", wire["execution_request"])["command"]
            if (
                command["kind"] != "asr"
                or command["task_kind"] != "asr_realtime"
                or command["stage_role"] != self._stage_role
                or "stream_epoch" not in command["audio"]
                or any(command["resources"].values())
                or identity.voice_revision_id is not None
                or identity.max_output_audio_ms is not None
                or request.output_stream_id is not None
            ):
                raise ValueError
            self._recognizer.validate_execution_target(
                RealtimeAsrExecutionTarget(
                    host_node_id=identity.host_node_id,
                    gateway_id=identity.gateway_id,
                    pool_id=identity.pool_id,
                    instance_id=identity.instance_id,
                    instance_generation=identity.instance_generation,
                    binding_revision_id=identity.binding_revision_id,
                )
            )
            parameters = command["parameters"]
            if (
                parameters["turn_detection"]["mode"] != "manual"
                or parameters["finalization"] != "full_segment"
                or parameters["max_segment_ms"] < parameters["preview_interval_ms"]
                or parameters["rollback_tokens"] != 0
                or parameters["alignment"] != "off"
                or parameters["diarization"] != "off"
                or parameters["vocabulary_set_revision"] is not None
                or parameters["prompt"] is not None
                or parameters["temperature"] != 0
                or parameters["timestamp_granularities"]
                or parameters["response_format"] != "json"
            ):
                raise ValueError
            policy = AsrPolicy(
                identity.policy_revision_id,
                language=parameters["language"],
                timeout_seconds=parameters["final_deadline_ms"] / 1000,
            )
        except KeyError, TypeError, ValueError, OverflowError, RecursionError:
            raise InvalidExecutionRequestError(
                "The realtime ASR command or configured native target does not match"
            ) from None
        return policy, parameters["max_segment_ms"]

    async def prepare(
        self, request: SubmitRequest, segment: RealtimeAsrSegment
    ) -> PreparedRealtimeAsr:
        """Resolve and convert the requested range without a network request."""
        policy, max_segment_ms = self._resolve(request)
        start, end, rate = segment.start_sample, segment.end_sample, segment.sample_rate_hz
        if (
            type(rate) is not int
            or rate not in (_NATIVE_RATE, 24_000, 48_000)
            or type(start) is not int
            or type(end) is not int
            or not 0 <= start < end
            or type(segment.pcm) is not bytes
            or len(segment.pcm) != (end - start) * 2
            or (end - start) * 1000 > max_segment_ms * rate
        ):
            raise InvalidExecutionRequestError("Invalid realtime ASR PCM range")
        try:
            pcm = segment.pcm
            if rate != _NATIVE_RATE:
                pcm = await asyncio.to_thread(_resample, pcm, rate)
        except ValueError, av.error.FFmpegError:
            raise InvalidExecutionRequestError("Invalid realtime ASR native audio input") from None
        return PreparedRealtimeAsr(
            policy=policy,
            pcm16=pcm,
            pcm_digest=DIGEST_PREFIX + hashlib.sha256(pcm).hexdigest(),
            served_model=self._recognizer.served_model,
        )

    async def transcribe_prepared(
        self,
        prepared: PreparedRealtimeAsr,
        *,
        native_request_id: str,
        on_preview: Callable[[str], Awaitable[None]],
        cancelled: Callable[[], bool],
        remaining_timeout_s: float,
        send_guard: Callable[[], AbstractAsyncContextManager[None]],
    ) -> AsrText:
        """Send by the persisted ID and await a verified terminal response."""
        if not math.isfinite(remaining_timeout_s) or remaining_timeout_s <= 0:
            raise AsrCallError(AsrFailure.DEADLINE_EXCEEDED, request_may_have_run=False)
        if prepared.served_model != self._recognizer.served_model:
            raise InvalidExecutionRequestError("The prepared ASR range uses another native model")
        return await self._recognizer.transcribe_segment(
            AsrAudio(native_request_id, prepared.pcm16),
            prepared.policy,
            cancelled=cancelled,
            on_preview=on_preview,
            send_guard=send_guard,
            timeout_seconds=remaining_timeout_s,
        )
