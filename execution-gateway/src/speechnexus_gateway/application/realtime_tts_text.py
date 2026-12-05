"""Text command identity and acknowledgment for one admitted TTS stream."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from speechnexus_gateway.application.realtime_tts_units import RealtimeTtsUnitTerminal
from speechnexus_gateway.domain.canonical import command_digest
from speechnexus_gateway.domain.realtime_stream import RealtimeStreamIdentity, RealtimeTtsClaim

type TextErrorCode = Literal[
    "invalid_envelope",
    "text_gap",
    "text_conflict",
    "text_finished",
    "text_commit_invalid",
    "credit_exceeded",
]


class RealtimeTtsTextError(ValueError):
    def __init__(self, code: TextErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class RealtimeTtsTextCommand:
    kind: Literal["stream.text.append", "stream.text.commit", "stream.text.finish"]
    text_seq: int
    codepoint: int
    text: str = field(default="", repr=False)

    def __post_init__(self) -> None:
        if (
            not 0 <= self.text_seq <= 2**53 - 1
            or not 0 <= self.codepoint <= 2**53 - 1
            or any(0xD800 <= ord(character) <= 0xDFFF for character in self.text)
        ):
            raise RealtimeTtsTextError("invalid_envelope", "Invalid text sequence or scalar value.")

    @property
    def digest(self) -> str:
        return command_digest([self.kind, self.text_seq, self.codepoint, self.text])


@dataclass(frozen=True, slots=True)
class RealtimeTtsTextAck:
    text_seq: int
    accepted: int
    committed: int
    credit: int
    finished: bool

    @classmethod
    def initial(cls, credit: int) -> RealtimeTtsTextAck:
        return cls(-1, 0, 0, credit, False)

    def advance(self, command: RealtimeTtsTextCommand) -> RealtimeTtsTextAck:
        if command.text_seq != self.text_seq + 1:
            raise RealtimeTtsTextError("text_gap", "The text sequence is not contiguous.")
        if self.finished:
            raise RealtimeTtsTextError("text_finished", "Text input is already finished.")
        checkpoint = replace(self, text_seq=command.text_seq)
        if command.kind == "stream.text.append":
            if command.codepoint != self.accepted:
                raise RealtimeTtsTextError("text_gap", "The append offset is not contiguous.")
            accepted = self.accepted + len(command.text)
            if accepted > self.credit:
                raise RealtimeTtsTextError("credit_exceeded", "The append exceeds text credit.")
            return replace(checkpoint, accepted=accepted)
        if command.kind == "stream.text.finish":
            if command.codepoint != self.accepted:
                raise RealtimeTtsTextError("text_commit_invalid", "The final offset is incorrect.")
            return replace(checkpoint, committed=self.accepted, finished=True)
        if not self.committed <= command.codepoint <= self.accepted:
            raise RealtimeTtsTextError("text_commit_invalid", "The commit offset is out of range.")
        return replace(checkpoint, committed=command.codepoint)


@dataclass(frozen=True, slots=True)
class RealtimeTtsTextReceipt:
    ack: RealtimeTtsTextAck
    replayed: bool


class RealtimeTtsStreamProcessor(Protocol):
    def claim(
        self,
        opening: RealtimeStreamIdentity,
        *,
        pcm_sample_rate_hz: int,
        input_credit_codepoints: int,
        max_message_bytes: int,
    ) -> RealtimeTtsClaim: ...

    def ensure_active(self, claim: RealtimeTtsClaim) -> None: ...

    def accept_text(
        self, claim: RealtimeTtsClaim, command: RealtimeTtsTextCommand
    ) -> RealtimeTtsTextReceipt: ...

    def complete_delivery(
        self, claim: RealtimeTtsClaim, *, text_seq: int, end_sample: int
    ) -> None: ...

    async def synthesize(
        self,
        claim: RealtimeTtsClaim,
        *,
        text_seq: int,
        text: str,
        on_pcm: Callable[[int, bytes], Awaitable[None]],
    ) -> RealtimeTtsUnitTerminal: ...
