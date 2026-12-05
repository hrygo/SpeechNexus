"""Durable identities for a realtime session and its original admission."""

from collections.abc import Set
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal, Protocol

from speechnexus_backend.speech.domain.admission import AdmissionFact
from speechnexus_backend.speech.domain.owners import REALTIME_ASR_POOL, REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.runtime_intents import identifier, integer
from speechnexus_backend.speech.domain.tts_settlement import AbortReason

REALTIME_INITIAL_STREAM_EPOCH = 1
REALTIME_PUBLIC_MAX_MESSAGE_BYTES = 16_384
REALTIME_DUPLEX_TASK_KIND: Final = "duplex_realtime"
DEFERRED_TTS_SESSION_PREFIX: Final = "sess_pcm_"

type CancelMode = Literal["abort", "drain"]
type SessionStatus = Literal[
    "created", "admitting", "active", "draining", "closed", "expired", "failed"
]
type RealtimeTaskKind = Literal["asr_realtime", "tts_realtime"]
type RealtimeStageRole = Literal["asr_preview", "asr_review", "tts_talker"]
type RealtimeOperationKind = Literal["asr", "tts"]
type RealtimeOperationStatus = Literal["accepted", "running", "succeeded", "cancelled", "failed"]
type RealtimeOperationCleanup = Literal["pending", "quarantined", "complete"]

REALTIME_DUPLEX_OPERATION_KINDS: Final[tuple[RealtimeOperationKind, ...]] = ("asr", "tts")


class SessionNotFoundError(LookupError):
    """The deployment-scoped lookup confirms absence."""


class SessionConflictError(ValueError):
    """The key belongs to a different canonical intent."""


class SessionUnavailableError(RuntimeError):
    """The authority could not establish a result."""


class SessionOutcomeUnknownError(SessionUnavailableError):
    """A write may have committed. Retry only with the original key and intent."""


class SessionRejectedError(ValueError):
    """A confirmed workspace or configuration refusal."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class RealtimeTtsSlotWaitingError(SessionRejectedError):
    """A confirmed queue wait for the original realtime TTS operation."""

    def __init__(self) -> None:
        super().__init__("capacity_exhausted")


@dataclass(frozen=True, slots=True)
class SessionCreateIntent:
    deployment_id: str
    workspace_id: str
    key_digest: str | None = field(repr=False)
    request_digest: str
    expires_in_s: int
    request: dict[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class SessionPlan:
    """Public configuration and fixed private execution inputs share one persistence boundary."""

    effective_configuration: dict[str, Any] = field(repr=False)
    limits: dict[str, Any]
    command: dict[str, Any] = field(repr=False)

    @property
    def supports_public_review(self) -> bool:
        return _supports_stages(self.command, "asr_realtime")

    @property
    def supports_public_tts(self) -> bool:
        return _supports_stages(self.command, "tts_realtime")

    @property
    def supports_public_duplex(self) -> bool:
        components = self.command.get("components")
        return (
            self.command.get("task_kind") == REALTIME_DUPLEX_TASK_KIND
            and isinstance(components, dict)
            and components.keys() == set(REALTIME_DUPLEX_OPERATION_KINDS)
            and _supports_stages(components["asr"], "asr_realtime")
            and _supports_stages(components["tts"], "tts_realtime")
        )

    @property
    def has_public_asr_preview(self) -> bool:
        if self.supports_public_duplex:
            return "asr_preview" in self.command["components"]["asr"]["stage_roles"]
        return self.supports_public_review and "asr_preview" in self.command["stage_roles"]

    @property
    def defers_duplex_tts(self) -> bool:
        return self.supports_public_duplex and self.command.get("deferred_tts") is True

    @property
    def public_limits(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in self.limits.items()
            if key not in ("input_credit_codepoints", "max_output_audio_ms")
        }


def supported_realtime_roles(task_kind: object, roles: Set[str]) -> bool:
    if task_kind == "tts_realtime":
        return roles == {"tts_talker"}
    return (
        task_kind == "asr_realtime"
        and "asr_review" in roles
        and roles <= {"asr_review", "asr_preview"}
    )


def _supports_stages(command: object, task: RealtimeTaskKind) -> bool:
    if not isinstance(command, dict) or command.get("task_kind") != task:
        return False
    roles = command.get("stage_roles")
    if not isinstance(roles, list) or any(not isinstance(role, str) for role in roles):
        return False
    distinct = set(roles)
    return len(distinct) == len(roles) and supported_realtime_roles(task, distinct)


def realtime_public_operation_id(
    plan: SessionPlan, original_id: str, kind: RealtimeOperationKind
) -> str:
    """Address a public modality using its original admission identity."""
    operation_id = original_id
    if plan.supports_public_duplex:
        operation_id += realtime_duplex_operation_suffix(kind)
    identifier(operation_id)
    return operation_id


def realtime_duplex_operation_suffix(kind: RealtimeOperationKind) -> str:
    return f"-{kind}"


def deferred_tts_connection_id(session_id: str) -> str:
    suffix = session_id.removeprefix(DEFERRED_TTS_SESSION_PREFIX)
    if not suffix or suffix == session_id:
        raise ValueError("Expected a private duplex TTS session")
    value = "conn-pcm-" + suffix
    identifier(value)
    return value


@dataclass(frozen=True, slots=True)
class RealtimeOperation:
    operation_id: str
    session_id: str
    status: RealtimeOperationStatus
    cleanup_state: RealtimeOperationCleanup
    created_at: datetime
    updated_at: datetime
    receipt: dict[str, Any] | None = field(default=None, repr=False)
    error_code: str | None = None
    kind: RealtimeOperationKind = "asr"
    cancellation_requested_at: datetime | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class RealtimeTtsCancellation:
    """Immutable receipt for one request to cancel the original duplex TTS stage."""

    operation_id: str
    accepted: bool
    status: RealtimeOperationStatus
    cleanup_state: RealtimeOperationCleanup
    requested_at: datetime


@dataclass(frozen=True, slots=True)
class RealtimeSession:
    session_id: str
    deployment_id: str
    workspace_id: str
    created_at: datetime
    expires_at: datetime
    plan: SessionPlan
    status: SessionStatus
    closed_at: datetime | None = None
    cleanup_complete: bool = False
    # Live cleanup control is outside the persisted public response snapshot.
    close_mode: CancelMode | None = field(default=None, compare=False)
    operation: RealtimeOperation | None = field(default=None, compare=False)
    operations: tuple[RealtimeOperation, ...] = field(default=(), compare=False)
    tts_cancellation_state: Literal["pending", "complete"] | None = field(
        default=None, compare=False
    )

    @property
    def public_operations(self) -> tuple[RealtimeOperation, ...]:
        return (self.operation,) if self.operation is not None else self.operations


@dataclass(frozen=True, slots=True)
class RealtimeConnectionAdmission:
    """Original reservation receipt. Stream opening and cleanup use separate authority."""

    connection_id: str
    stream_epoch: int
    admitted_at: datetime
    fact: AdmissionFact


@dataclass(frozen=True, slots=True)
class RealtimeStreamStage:
    """Original runtime placement and lease authority for one required stage."""

    stage_id: str
    stage_role: RealtimeStageRole
    lease_id: str
    pool_id: str
    host_node_id: str
    gateway_id: str
    instance_id: str
    instance_generation: int
    fencing_token: int
    deadline_at_us: int


@dataclass(frozen=True, slots=True)
class RealtimeStreamHandoff:
    """Private original reservation evidence. Gateway still decides live execution authority."""

    deployment_id: str
    workspace_id: str
    session_id: str
    connection_id: str
    stream_epoch: int
    operation_id: str
    attempt_id: str
    binding_revision_id: str
    policy_revision_id: str
    stages: tuple[RealtimeStreamStage, ...]
    effective_configuration_document: str = field(repr=False)
    limits_document: str = field(repr=False)
    command_document: str = field(repr=False)
    submit_command_document: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class RealtimeAbortTarget:
    """The original Gateway submit and abort reason authorized by a durable close."""

    submit_intent_id: str
    operation_id: str
    attempt_id: str
    pool_id: str
    fencing_token: int
    reason: AbortReason

    def __post_init__(self) -> None:
        identifier(self.submit_intent_id)
        identifier(self.operation_id)
        identifier(self.attempt_id)
        if self.pool_id not in (REALTIME_ASR_POOL, REALTIME_TTS_POOL):
            raise ValueError("Invalid realtime abort pool")
        integer(self.fencing_token, minimum=1)


class RealtimeSessionStore(Protocol):
    def create(self, intent: SessionCreateIntent) -> RealtimeSession: ...

    def get(self, deployment_id: str, session_id: str) -> RealtimeSession: ...

    def cancel(
        self, deployment_id: str, session_id: str, mode: CancelMode, key_digest: str | None
    ) -> RealtimeSession: ...
