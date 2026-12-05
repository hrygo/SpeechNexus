"""The engine's own terminal answers; a fact, never a stop or budget decision."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from speechnexus_gateway.domain.canonical import DIGEST_PREFIX

_IDENTIFIER: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]")
_MAX_TERMINAL_RESPONSES: Final = 4096
_DIGEST: Final[re.Pattern[str]] = re.compile(re.escape(DIGEST_PREFIX) + r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class EngineTerminalResponse:
    """The engine's own terminal answers for one admitted execution.

    Only the adapter that issued the request(s) may build this, and only after every
    request returned a validated terminal response with no request outstanding. It is
    not a node-controller instance fact, not a timeout, disconnect or cancel
    acknowledgment, and it covers exactly one execution identity.
    """

    submit_intent_id: str
    response_ids: tuple[str, ...]
    observed_at: datetime

    def __post_init__(self) -> None:
        if (
            type(self.submit_intent_id) is not str
            or _IDENTIFIER.fullmatch(self.submit_intent_id) is None
        ):
            raise ValueError("an engine terminal fact needs a recorded execution")
        if (
            type(self.response_ids) is not tuple
            or not 1 <= len(self.response_ids) <= _MAX_TERMINAL_RESPONSES
            or any(
                type(value) is not str or _IDENTIFIER.fullmatch(value) is None
                for value in self.response_ids
            )
            or len(set(self.response_ids)) != len(self.response_ids)
        ):
            raise ValueError(
                "an engine terminal fact requires distinct original request identities"
            )
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None:
            raise ValueError("an engine terminal fact needs a timezone")


@dataclass(frozen=True, slots=True)
class RealtimeTerminalHistory:
    """The sealed stage's validated native answers in original send order."""

    submit_intent_id: str
    pool_id: str
    response_count: int
    response_ids_digest: str
    observed_at: datetime

    def __post_init__(self) -> None:
        if (
            type(self.submit_intent_id) is not str
            or _IDENTIFIER.fullmatch(self.submit_intent_id) is None
            or type(self.pool_id) is not str
            or _IDENTIFIER.fullmatch(self.pool_id) is None
            or type(self.response_count) is not int
            or not 1 <= self.response_count <= 0x1_0000_0000
            or type(self.response_ids_digest) is not str
            or _DIGEST.fullmatch(self.response_ids_digest) is None
            or not isinstance(self.observed_at, datetime)
            or self.observed_at.tzinfo is None
        ):
            raise ValueError("a realtime terminal fact needs a complete original inventory")


@dataclass(frozen=True, slots=True)
class DispatchAttestation:
    """What one file stage itself recorded about the engine requests it issued.

    Only the stage that owned every request can build this, and it is the single input
    that decides whether an execution completed without ever leaving this process. The
    counts are carried as data so the stop-evidence digest binds them rather than trusting
    a boolean, and so no consumer re-derives "zero" from another signal.
    """

    requests_dispatched: int
    responses_answered: int
    observed_at: datetime

    def __post_init__(self) -> None:
        if (
            type(self.requests_dispatched) is not int
            or type(self.responses_answered) is not int
            or self.requests_dispatched < 0
            or self.responses_answered < 0
            or self.responses_answered > self.requests_dispatched
        ):
            raise ValueError("a dispatch attestation needs ordered nonnegative counts")
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None:
            raise ValueError("a dispatch attestation needs a timezone")
