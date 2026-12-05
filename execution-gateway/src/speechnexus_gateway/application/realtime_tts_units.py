"""Original send permits, generated PCM and native done facts for realtime TTS."""

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from secrets import token_hex
from typing import Protocol, cast

from speechnexus_gateway.domain.canonical import (
    DIGEST_PREFIX,
    JsonValue,
    canonical_json,
    command_digest,
)
from speechnexus_gateway.domain.languages import AUTO_LANGUAGE
from speechnexus_gateway.domain.output_intervals import OutputIntervalWrite
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamIdentity, RealtimeTtsClaim
from speechnexus_gateway.domain.submission import InvalidExecutionRequestError
from speechnexus_gateway.domain.tts import TtsEngineFormat, TtsPolicy, TtsRequest, TtsTask

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_UNIT_VERSION = "realtime-tts-unit/v1"


def bind_realtime_tts_parameters(policy: TtsPolicy, parameters: Mapping[str, object]) -> TtsPolicy:
    """Apply the original command's utterance parameters to the approved native policy."""
    try:
        instructions = parameters["instructions"]
        language = parameters["language"]
        seed = parameters["seed"]
        speed = parameters["speed"]
        if (
            (instructions is not None and type(instructions) is not str)
            or type(language) is not str
            or (seed is not None and type(seed) is not int)
            or type(speed) not in (int, float)
        ):
            raise ValueError
        return replace(
            policy,
            instructions="" if instructions is None else instructions,
            language=None if language == AUTO_LANGUAGE else language,
            seed=seed,
            speed=cast(int | float, speed),
        )
    except KeyError, ValueError:
        raise InvalidExecutionRequestError("invalid admitted realtime TTS parameters") from None


def realtime_tts_unit_request_id(opening: RealtimeStreamIdentity, text_seq: int) -> str:
    """Gateway correlation for one original text-sequence send on one claimed stream."""
    return _unit_request_id(
        [_UNIT_VERSION, opening.submit_intent_id, opening.stream_id, opening.stream_epoch, text_seq]
    )


def realtime_tts_probe_request_id() -> str:
    """A fresh observation identity outside the send-permit inputs."""
    return _unit_request_id([_UNIT_VERSION, "readiness", token_hex(16)])


def _unit_request_id(parts: JsonValue) -> str:
    return "rtt-" + command_digest(parts).removeprefix(DIGEST_PREFIX)


@dataclass(frozen=True, slots=True)
class RealtimeTtsUnitIntent:
    """One immutable committed suffix and its effective native synthesis settings."""

    text_seq: int
    text: str = field(repr=False)
    served_model: str = field(repr=False)
    policy: TtsPolicy = field(repr=False)

    def __post_init__(self) -> None:
        if (
            type(self.text_seq) is not int
            or not 0 <= self.text_seq <= 2**53 - 1
            or type(self.served_model) is not str
            or _MODEL.fullmatch(self.served_model) is None
            or not isinstance(self.policy, TtsPolicy)
            or self.policy.task is not TtsTask.CUSTOM_VOICE
            or self.policy.engine_format is not TtsEngineFormat.PCM
            or self.policy.speed != 1.0
            or self.policy.sample_rate_hz != 24_000
        ):
            raise InvalidExecutionRequestError("invalid realtime TTS synthesis unit")
        try:
            TtsRequest("realtime-tts", self.text)
            _ = self.policy.digest
        except ValueError:
            raise InvalidExecutionRequestError("invalid realtime TTS text or policy") from None

    def document(self) -> str:
        """Retain the effective input and policy without endpoint credentials."""
        return canonical_json(
            {
                "version": _UNIT_VERSION,
                "text": self.text,
                "served_model": self.served_model,
                "policy": cast(JsonValue, asdict(self.policy)),
            }
        )

    @property
    def max_samples(self) -> int:
        return min(
            self.policy.max_pcm_bytes // 2,
            self.policy.max_audio_ms * self.policy.sample_rate_hz // 1000,
        )


@dataclass(frozen=True, slots=True)
class RealtimeTtsUnitDispatch:
    """Only the invocation that received the durable commit owns this send permit."""

    opening: RealtimeStreamIdentity
    submit_request_digest: str
    intent: RealtimeTtsUnitIntent
    sample_start: int
    recorded_at: datetime

    @property
    def request_id(self) -> str:
        return realtime_tts_unit_request_id(self.opening, self.intent.text_seq)

    @property
    def request(self) -> TtsRequest:
        return TtsRequest(self.request_id, self.intent.text)


@dataclass(frozen=True, slots=True)
class RealtimeTtsUnitTerminal:
    """A validated native done observation correlated inside the same HTTP response."""

    request_id: str
    sample_count: int
    sample_rate_hz: int
    policy_digest: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class RealtimeTtsRetirementCandidate:
    """Identity of one durable send permit, without its private request body."""

    submit_intent_id: str
    text_seq: int
    stream_id: str
    stream_epoch: int
    request_id: str
    recorded_at_us: int

    @property
    def key(self) -> tuple[str, int]:
        return self.submit_intent_id, self.text_seq


class RealtimeTtsUnitLedger(Protocol):
    def begin_realtime_tts_unit(
        self,
        opening: RealtimeStreamIdentity,
        claim: RealtimeTtsClaim,
        unit: RealtimeTtsUnitIntent,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> RealtimeTtsUnitDispatch: ...

    def append_realtime_tts_pcm(
        self,
        dispatch: RealtimeTtsUnitDispatch,
        claim: RealtimeTtsClaim,
        start_sample: int,
        sample_count: int,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> OutputIntervalWrite: ...

    def record_realtime_tts_unit_terminal(
        self,
        dispatch: RealtimeTtsUnitDispatch,
        terminal: RealtimeTtsUnitTerminal,
        *,
        gateway_id: str,
        host_node_id: str,
    ) -> None: ...
