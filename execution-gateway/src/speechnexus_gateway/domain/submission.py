"""Submission intent identity, execution state and stop-evidence rules.

These rules mirror the invariants of ``contracts/internal/execution-control.openapi.yaml``:
an intent is persisted before an engine request, a repeated intent never causes a
second dispatch, an ambiguous dispatch stays quarantined while holding capacity,
and a failure that never reached the engine records ``not_required`` instead of
fabricating stop evidence. Scheduler independently decides capacity release.

The port that persists the intent is ``create_submit`` in
``contracts/internal/coordination-transactions.schema.json``: it validates the complete
execution request against the authoritative lease rows, writes one intent, and never
dispatches. A replay compares the whole effective request, so the request digest and its
canonical document travel with the intent.
"""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final

from speechnexus_gateway.domain.canonical import JsonValue, canonical_json, command_digest
from speechnexus_gateway.domain.execution_results import (
    ExecutionAudioStagingResult,
    ExecutionStagingResult,
    StagingResult,
    result_matches_output,
)

_DIGEST_PATTERN: Final = re.compile(r"^sha256:[0-9a-f]{64}$")
_IDENTIFIER_PATTERN: Final = re.compile(r"^[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]$")
_IDENTIFIER_MAX_LENGTH: Final = 128
_SAMPLE_RATES: Final = frozenset({16000, 24000, 48000})
_MIN_OUTPUT_AUDIO_MS: Final = 100
_MAX_INT64: Final = 2**63 - 1
# Process read bound for private stored requests; not a new wire default or quota authority.
MAX_ORIGINAL_COMMAND_BYTES: Final = 32 * 1024 * 1024


class ExecutionState(StrEnum):
    """Authoritative gateway execution state."""

    SUBMITTING = "submitting"
    EXECUTING = "executing"
    STOPPING = "stopping"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"
    UNKNOWN_QUARANTINED = "unknown_quarantined"

    @property
    def holds_capacity(self) -> bool:
        """Whether the state still owns reserved capacity."""
        return self in {
            ExecutionState.SUBMITTING,
            ExecutionState.EXECUTING,
            ExecutionState.STOPPING,
            ExecutionState.UNKNOWN_QUARANTINED,
        }

    @property
    def is_terminal(self) -> bool:
        return self in {ExecutionState.SUCCEEDED, ExecutionState.FAILED, ExecutionState.ABORTED}


class CleanupState(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    COMPLETE = "complete"
    QUARANTINED = "quarantined"


class LeaseState(StrEnum):
    """Reservation states a submit may observe on the authoritative lease row."""

    RESERVED = "reserved"
    EXECUTING = "executing"
    STOPPING = "stopping"
    RELEASED = "released"
    QUARANTINED = "quarantined"

    @property
    def accepts_submit(self) -> bool:
        """Only a lease that has not stopped or been isolated may take a first submit."""
        return self in {LeaseState.RESERVED, LeaseState.EXECUTING}


class LeaseCleanupState(StrEnum):
    """Content-cleanup progress of the reservation a submit claims."""

    PENDING = "pending"
    COMPLETE = "complete"

    @property
    def accepts_submit(self) -> bool:
        """A reservation being cleaned up never takes a first submit."""
        return self is LeaseCleanupState.PENDING


class EngineInstanceState(StrEnum):
    """Lifecycle state of the engine instance a lease generation points at.

    Mirrors ``engine_instances.instance_state`` and the shared runtime-state enum. Only
    ``ready`` accepts new work: every other state either has not finished loading, is
    being drained, or may still hold the resources of an execution nobody confirmed.
    """

    PREPARING = "preparing"
    LOADING = "loading"
    WARMING_UP = "warming_up"
    READY = "ready"
    DRAINING = "draining"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"
    QUARANTINED = "quarantined"

    @property
    def accepts_submit(self) -> bool:
        return self is EngineInstanceState.READY


class StopEvidenceKind(StrEnum):
    """What proved that one execution no longer holds reserved capacity.

    ``NOT_DISPATCHED`` is the only kind that is not an engine or controller answer: the
    executing stage recorded that it issued zero engine requests, so nothing was running
    and nothing needed stopping. It never stands in for a missing answer on a dispatched
    execution, and it is built by exactly one constructor (``undispatched_stop_evidence``).
    """

    NONE = "none"
    ENGINE_ABORT_ACK = "engine_abort_ack"
    ENGINE_TERMINAL_RESPONSE = "engine_terminal_response"
    NOT_DISPATCHED = "not_dispatched"
    INSTANCE_TERMINATED_BY_CONTROLLER = "instance_terminated_by_controller"
    OPERATOR_VERIFIED_INSTANCE_TERMINATED = "operator_verified_instance_terminated"
    UNCONFIRMED_TIMEOUT = "unconfirmed_timeout"


#: Kinds that may close a ``succeeded`` execution. Both prove there is no running work
#: left to stop: an engine terminal answer for dispatched requests, or the stage's own
#: record that it never dispatched one.
SUCCESS_STOP_EVIDENCE_KINDS: frozenset[StopEvidenceKind] = frozenset(
    {StopEvidenceKind.ENGINE_TERMINAL_RESPONSE, StopEvidenceKind.NOT_DISPATCHED}
)


class AbortAcknowledgement(StrEnum):
    """What the engine answered about one already-issued abort identity.

    Only a decided answer ends the dispatch attempts of an original receipt: the
    request identity was delivered and the engine either aborted it or reported it
    already ended. `unknown` means the gateway learned nothing and must retry the
    original identity after its bounded lease expires; it is never stop evidence.
    """

    UNKNOWN = "unknown"
    ABORTED = "aborted"
    ALREADY_TERMINAL = "already_terminal"

    @property
    def decided(self) -> bool:
        return self is not AbortAcknowledgement.UNKNOWN


class ExecutionErrorCode(StrEnum):
    STALE_FENCING_TOKEN = "stale_fencing_token"
    GATEWAY_BARRIER_FENCED = "gateway_barrier_fenced"
    SUBMIT_INTENT_CONFLICT = "submit_intent_conflict"
    INSTANCE_GENERATION_MISMATCH = "instance_generation_mismatch"
    INSTANCE_DRAINING = "instance_draining"
    LEASE_NOT_ACTIVE = "lease_not_active"
    POLICY_OR_RESOURCE_DISABLED = "policy_or_resource_disabled"
    ENGINE_UNREACHABLE = "engine_unreachable"
    ENGINE_TRANSPORT_UNKNOWN = "engine_transport_unknown"
    CANCELLATION_UNCONFIRMED = "cancellation_unconfirmed"
    EXECUTION_CLEANUP_PENDING = "execution_cleanup_pending"
    INVALID_EXECUTION_REQUEST = "invalid_execution_request"
    COMPONENT_CREDENTIAL_INVALID = "component_credential_invalid"


@dataclass(frozen=True, slots=True)
class TerminalShape:
    """What one persisted execution error code proves about dispatch and capacity.

    These are the only facts a consumer needs to decide whether it may retry,
    release, or must reconcile. One code owns exactly one shape: the gateway
    never records the same code on terminals with different dispatch or capacity
    facts.
    """

    possibly_dispatched: bool
    holds_capacity: bool
    needs_coordination: bool


#: Codes that may close an execution the gateway proved never left this process.
UNSENT_EXECUTION_ERROR_CODES: Final = frozenset(
    {
        ExecutionErrorCode.GATEWAY_BARRIER_FENCED,
        ExecutionErrorCode.INVALID_EXECUTION_REQUEST,
        ExecutionErrorCode.LEASE_NOT_ACTIVE,
        ExecutionErrorCode.POLICY_OR_RESOURCE_DISABLED,
        ExecutionErrorCode.ENGINE_UNREACHABLE,
    }
)
#: Codes that may only describe an execution whose engine request may exist.
HELD_EXECUTION_ERROR_CODES: Final = frozenset(
    {
        ExecutionErrorCode.ENGINE_TRANSPORT_UNKNOWN,
        ExecutionErrorCode.CANCELLATION_UNCONFIRMED,
        ExecutionErrorCode.EXECUTION_CLEANUP_PENDING,
    }
)

_UNSENT_TERMINAL = TerminalShape(False, False, False)
_HELD_TERMINAL = TerminalShape(True, True, True)


def execution_terminal_shape(error_code: ExecutionErrorCode) -> TerminalShape:
    """Return the one terminal shape a persisted execution code proves.

    A rejection-only code never becomes a persisted execution reason, so asking
    for its terminal shape is a caller error rather than an invitation to guess.
    """
    if error_code in UNSENT_EXECUTION_ERROR_CODES:
        return _UNSENT_TERMINAL
    if error_code in HELD_EXECUTION_ERROR_CODES:
        return _HELD_TERMINAL
    raise ValueError(f"{error_code} is a control rejection, not an execution terminal reason")


class DispatchResult(StrEnum):
    """What the gateway knows after attempting one engine request.

    ``REJECTED`` is a refusal the gateway proved deterministically while it still
    held the frozen request: the command cannot be served and no engine request
    exists. ``NOT_SENT`` is the other deterministic local hand-off failure (for
    example an unavailable worker or a deadline that already passed); its
    ``DispatchOutcome`` carries the unsent reason. Neither result may become an
    unknown transport fact.
    """

    ACKNOWLEDGED = "acknowledged"
    NOT_SENT = "not_sent"
    REJECTED = "rejected"
    RESPONSE_LOST = "response_lost"


class EngineObservedState(StrEnum):
    """Outcome the engine reports for a request identity the gateway already issued."""

    EXECUTING = "executing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


_CLEANUP_BY_STATE: Final[dict[ExecutionState, frozenset[CleanupState]]] = {
    ExecutionState.SUBMITTING: frozenset({CleanupState.PENDING}),
    ExecutionState.EXECUTING: frozenset({CleanupState.PENDING}),
    ExecutionState.STOPPING: frozenset({CleanupState.PENDING}),
    ExecutionState.SUCCEEDED: frozenset({CleanupState.COMPLETE}),
    ExecutionState.FAILED: frozenset({CleanupState.NOT_REQUIRED, CleanupState.COMPLETE}),
    ExecutionState.ABORTED: frozenset({CleanupState.COMPLETE}),
    ExecutionState.UNKNOWN_QUARANTINED: frozenset({CleanupState.QUARANTINED}),
}


class ExecutionRejectedError(Exception):
    """A submission or stop request the gateway refuses to accept."""

    error_code: ExecutionErrorCode


class InvalidExecutionRequestError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.INVALID_EXECUTION_REQUEST


class ComponentCredentialInvalidError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.COMPONENT_CREDENTIAL_INVALID


class SubmitIntentConflictError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.SUBMIT_INTENT_CONFLICT


class CancellationUnconfirmedError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.CANCELLATION_UNCONFIRMED


class ExecutionCleanupPendingError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.EXECUTION_CLEANUP_PENDING


class LeaseNotActiveError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.LEASE_NOT_ACTIVE


class StaleFencingTokenError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.STALE_FENCING_TOKEN


class InstanceGenerationMismatchError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.INSTANCE_GENERATION_MISMATCH


class InstanceDrainingError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.INSTANCE_DRAINING


class GatewayBarrierFencedError(ExecutionRejectedError):
    error_code = ExecutionErrorCode.GATEWAY_BARRIER_FENCED


class SubmissionOutcomeUnknownError(Exception):
    """The store cannot prove whether the transaction committed.

    Recovery is a read of the original identity; the caller must not repeat the write
    or dispatch as if the intent did not exist.
    """

    code: str = "outcome_unknown"
    recovery: str = "query_original"


class SubmissionStoreError(Exception):
    """A store failure that is not a business rejection of the request.

    ``code`` and ``recovery`` are the transaction error code and recovery hint from
    ``contracts/internal/coordination-transactions.schema.json``; an interface layer maps
    them instead of inventing new codes.
    """

    code: str = "reconciliation_required"
    recovery: str = "reconcile"


class SubmissionStoreUnavailableError(SubmissionStoreError):
    """No transaction was committed, so retrying the same request is safe."""

    recovery = "retry_transaction"


class SubmissionIntentExistsError(SubmissionStoreError):
    """The submit identity or its lease already owns a durable intent."""

    code = "idempotency_conflict"
    recovery = "query_original"


class StaleSubmissionVersionError(SubmissionStoreError):
    """The stored intent moved on since the caller read it."""

    code = "version_conflict"
    recovery = "query_current_authority"


class StopEvidenceConflictError(SubmissionStoreError):
    """An evidence identity or an already closed execution has another fact."""

    code = "idempotency_conflict"
    recovery = "query_original"


@dataclass(frozen=True, slots=True)
class SubmissionIdentity:
    """Frozen identity and budget identity of one attempt."""

    submit_intent_id: str
    lease_id: str
    operation_id: str
    attempt_id: str
    stage_id: str
    workspace_id: str
    pool_id: str
    host_node_id: str
    gateway_id: str
    instance_id: str
    instance_generation: int
    binding_revision_id: str
    policy_revision_id: str
    voice_revision_id: str | None
    fencing_token: int
    command_digest: str
    deadline_at: datetime
    max_output_audio_ms: int | None = None
    sample_rate_hz: int | None = None

    def __post_init__(self) -> None:
        if not _DIGEST_PATTERN.match(self.command_digest):
            raise ValueError("command_digest must be sha256:<64 lowercase hex>")
        if self.instance_generation < 1:
            raise ValueError("instance_generation must be positive")
        if self.fencing_token < 1:
            raise ValueError("fencing_token must be positive")
        if (self.max_output_audio_ms is None) != (self.sample_rate_hz is None):
            raise ValueError("sample_rate_hz is required exactly when max_output_audio_ms is set")
        if self.sample_rate_hz is not None and self.sample_rate_hz not in _SAMPLE_RATES:
            raise ValueError("sample_rate_hz must be 16000, 24000 or 48000")
        if self.max_output_audio_ms is not None and self.max_output_audio_ms < _MIN_OUTPUT_AUDIO_MS:
            raise ValueError("max_output_audio_ms must be at least 100")


@dataclass(frozen=True, slots=True)
class LeaseFacts:
    """Authoritative lease and attempt facts, read under the submit port's row locks.

    A claim is never trusted on its own: the adapter locks the pool, the attempt and the
    lease, then :func:`verify_submit_identity` compares every shared field with these rows
    and :func:`verify_submit_eligibility` checks the deadline and instance facts.
    """

    lease_id: str
    operation_id: str
    attempt_id: str
    stage_id: str
    workspace_id: str
    pool_id: str
    host_node_id: str
    gateway_id: str
    instance_id: str
    instance_generation: int
    fencing_token: int
    lease_state: LeaseState
    lease_cleanup_state: LeaseCleanupState
    deadline_at: datetime
    instance_state: EngineInstanceState
    instance_current_generation: int
    instance_last_fencing_token: int
    binding_revision_id: str
    policy_revision_id: str


def verify_submit_identity(
    identity: SubmissionIdentity,
    facts: LeaseFacts,
    *,
    sealed_min_fencing_token: int | None,
    allow_released: bool = False,
) -> None:
    """Reject a submit that disagrees with the locked authority, or with a sealed barrier."""
    claimed = (
        ("lease_id", identity.lease_id, facts.lease_id),
        ("operation_id", identity.operation_id, facts.operation_id),
        ("attempt_id", identity.attempt_id, facts.attempt_id),
        ("stage_id", identity.stage_id, facts.stage_id),
        ("workspace_id", identity.workspace_id, facts.workspace_id),
        ("pool_id", identity.pool_id, facts.pool_id),
        ("host_node_id", identity.host_node_id, facts.host_node_id),
        ("gateway_id", identity.gateway_id, facts.gateway_id),
        ("instance_id", identity.instance_id, facts.instance_id),
        ("binding_revision_id", identity.binding_revision_id, facts.binding_revision_id),
        ("policy_revision_id", identity.policy_revision_id, facts.policy_revision_id),
    )
    for name, claimed_value, authoritative_value in claimed:
        if claimed_value != authoritative_value:
            raise InvalidExecutionRequestError(
                f"submit identity disagrees with the lease on {name}"
            )
    if identity.instance_generation != facts.instance_generation:
        raise InstanceGenerationMismatchError(
            "submit identity disagrees with the lease on instance_generation"
        )
    if identity.fencing_token != facts.fencing_token:
        raise StaleFencingTokenError("submit identity disagrees with the lease on fencing_token")
    if not facts.lease_state.accepts_submit and not (
        allow_released and facts.lease_state is LeaseState.RELEASED
    ):
        raise LeaseNotActiveError(f"lease is {facts.lease_state}")
    if sealed_min_fencing_token is not None and identity.fencing_token < sealed_min_fencing_token:
        raise GatewayBarrierFencedError(
            "a sealed gateway barrier already requires a higher fencing token"
        )


def verify_submit_eligibility(
    identity: SubmissionIdentity, facts: LeaseFacts, *, now: datetime, allow_released: bool = False
) -> None:
    """Reject a submit the authority no longer calls eligible at ``now``.

    ``now`` is the control store's clock inside the same transaction, so a caller's clock
    skew cannot extend or cut a deadline. The rules mirror the frozen preconditions: the
    reservation must still be inside its deadline and not being cleaned up, the requested
    deadline must lie between now and that reservation deadline, the instance must be
    ``ready`` at the claimed generation, and the instance must not have accepted a higher
    fencing token already.
    """
    if identity.deadline_at.tzinfo is None or identity.deadline_at.utcoffset() is None:
        raise InvalidExecutionRequestError("a submit deadline must carry a timezone")
    if facts.deadline_at <= now:
        raise LeaseNotActiveError("the reservation deadline has passed")
    if not facts.lease_cleanup_state.accepts_submit and not (
        allow_released
        and facts.lease_state is LeaseState.RELEASED
        and facts.lease_cleanup_state is LeaseCleanupState.COMPLETE
    ):
        raise LeaseNotActiveError(f"lease cleanup is {facts.lease_cleanup_state}")
    deadline_at = identity.deadline_at.astimezone(UTC)
    if deadline_at <= now:
        raise LeaseNotActiveError("the requested deadline has passed")
    if deadline_at > facts.deadline_at:
        raise LeaseNotActiveError("the requested deadline is beyond the reservation deadline")
    if identity.fencing_token < facts.instance_last_fencing_token:
        raise StaleFencingTokenError("the instance already accepted a higher fencing token")
    if not facts.instance_state.accepts_submit:
        raise InstanceDrainingError(f"instance is {facts.instance_state}")
    if facts.instance_current_generation != identity.instance_generation:
        raise InstanceDrainingError("the instance generation head moved past this generation")


def verify_result_eligibility(
    identity: SubmissionIdentity,
    facts: LeaseFacts,
    *,
    sealed_min_fencing_token: int | None,
    now: datetime,
    allow_released: bool = False,
) -> None:
    """Check current owner and deadline for a result from already accepted work."""
    verify_submit_identity(
        identity,
        facts,
        sealed_min_fencing_token=sealed_min_fencing_token,
        allow_released=allow_released,
    )
    if (
        facts.lease_state is LeaseState.RELEASED
        and facts.lease_cleanup_state is not LeaseCleanupState.COMPLETE
    ):
        raise LeaseNotActiveError("the released reservation has incomplete cleanup")
    if facts.instance_state not in {EngineInstanceState.READY, EngineInstanceState.DRAINING}:
        raise InstanceDrainingError("the result's instance is no longer executing work")
    # Reuse all deadline, cleanup, generation and fencing rules. This conversion
    # only permits completion during drain; no submit caller uses this function.
    verify_submit_eligibility(
        identity,
        replace(facts, instance_state=EngineInstanceState.READY),
        now=now,
        allow_released=allow_released,
    )


def hard_output_ceiling_samples(
    *, max_output_audio_ms: int | None, sample_rate_hz: int | None
) -> int | None:
    """Return the frozen sample ceiling, or ``None`` for a stage that emits no audio."""
    if (max_output_audio_ms is None) != (sample_rate_hz is None):
        raise ValueError("sample_rate_hz is required exactly when max_output_audio_ms is set")
    if max_output_audio_ms is None or sample_rate_hz is None:
        return None
    if max_output_audio_ms < _MIN_OUTPUT_AUDIO_MS:
        raise ValueError("max_output_audio_ms must be at least 100")
    if sample_rate_hz not in _SAMPLE_RATES:
        raise ValueError("sample_rate_hz must be 16000, 24000 or 48000")
    if max_output_audio_ms * sample_rate_hz > _MAX_INT64:
        raise ValueError("the output ceiling overflows a signed 64-bit sample count")
    return -(-max_output_audio_ms * sample_rate_hz // 1000)


def max_output_audio_ms_for(*, ceiling_samples: int, sample_rate_hz: int) -> int:
    """Invert :func:`hard_output_ceiling_samples` exactly, never by rounding down.

    A stored ceiling that does not represent a whole millisecond would silently widen or
    narrow the frozen output budget, so it is reported instead of reinterpreted.
    """
    if ceiling_samples < 0:
        raise ValueError("hard_output_ceiling_samples must not be negative")
    if sample_rate_hz not in _SAMPLE_RATES:
        raise ValueError("sample_rate_hz must be 16000, 24000 or 48000")
    scaled = ceiling_samples * 1000
    if scaled % sample_rate_hz:
        raise ValueError("hard_output_ceiling_samples is not a whole-millisecond ceiling")
    return scaled // sample_rate_hz


def derived_output_stream_id(operation_id: str, attempt_id: str) -> str:
    """Name the one logical output stream of an attempt that emits PCM.

    The frozen request carries the output ceiling and sample rate but no stream name, and
    every stage submission of an attempt contributes to the same logical stream. The name
    is therefore derived from the attempt, remains a valid identifier, and never grows past
    the contract bound: longer identities keep a prefix plus a digest of the full pair.
    """
    candidate = f"{operation_id}.{attempt_id}"
    if len(candidate) <= _IDENTIFIER_MAX_LENGTH:
        return candidate
    digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()[:32]
    return f"{operation_id[:80]}.{digest}"


def contract_instant_text(value: datetime) -> str:
    """Serialize an instant the way the canonical request document must contain it.

    The gateway resolves the wire value before digesting anything, so the same instant is
    written the same way whatever offset the caller used.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("execution instants must be timezone aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class SubmitRequest:
    """A submission as received at the gateway boundary.

    ``output_stream_id`` is the ``create_submit`` sibling of the execution request: the
    contract requires it exactly for stages that emit PCM, and forbids it otherwise.
    """

    identity: SubmissionIdentity
    command: JsonValue
    output_stream_id: str | None = None

    def __post_init__(self) -> None:
        if (self.output_stream_id is None) != (self.identity.sample_rate_hz is None):
            raise ValueError("output_stream_id is required exactly when sample_rate_hz is set")

    @property
    def effective_request(self) -> JsonValue:
        """The resolved request, in the shape the persisted document must carry."""
        identity = self.identity
        execution_request: dict[str, JsonValue] = {
            "submit_intent_id": identity.submit_intent_id,
            "lease_id": identity.lease_id,
            "operation_id": identity.operation_id,
            "attempt_id": identity.attempt_id,
            "stage_id": identity.stage_id,
            "workspace_id": identity.workspace_id,
            "pool_id": identity.pool_id,
            "host_node_id": identity.host_node_id,
            "gateway_id": identity.gateway_id,
            "instance_id": identity.instance_id,
            "instance_generation": identity.instance_generation,
            "binding_revision_id": identity.binding_revision_id,
            "policy_revision_id": identity.policy_revision_id,
            "voice_revision_id": identity.voice_revision_id,
            "fencing_token": identity.fencing_token,
            "command_digest": identity.command_digest,
            "command": self.command,
            "deadline_at": contract_instant_text(identity.deadline_at),
            "max_output_audio_ms": identity.max_output_audio_ms,
            "sample_rate_hz": identity.sample_rate_hz,
        }
        return {"execution_request": execution_request, "output_stream_id": self.output_stream_id}

    @property
    def request_document(self) -> str:
        """Canonical text persisted next to the intent so the request stays recoverable."""
        return canonical_json(self.effective_request)

    @property
    def request_digest(self) -> str:
        """Digest of the complete effective request, not only of ``command``."""
        return command_digest(self.effective_request)


@dataclass(frozen=True, slots=True)
class VerifiedStopEvidence:
    """Stop evidence that can release capacity only with both confirmations."""

    evidence_id: str
    submit_intent_id: str
    evidence_kind: StopEvidenceKind
    evidence_digest: str
    observed_at_us: int
    execution_stopped: bool
    resources_released: bool
    reason: str | None

    def __post_init__(self) -> None:
        if not _DIGEST_PATTERN.match(self.evidence_digest):
            raise ValueError("evidence_digest must be sha256:<64 lowercase hex>")
        identifier = re.compile(r"[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]")
        if not identifier.fullmatch(self.evidence_id) or not identifier.fullmatch(
            self.submit_intent_id
        ):
            raise ValueError("stop evidence identifiers must match the shared Identifier domain")
        if type(self.observed_at_us) is not int or not 0 <= self.observed_at_us <= 2**53 - 1:
            raise ValueError("observed_at_us must be a nonnegative safe integer")
        if self.reason is not None and (
            not self.reason.strip() or not 1 <= len(self.reason) <= 2000
        ):
            raise ValueError("reason must contain non-whitespace text of at most 2000 characters")
        if (
            self.evidence_kind is StopEvidenceKind.OPERATOR_VERIFIED_INSTANCE_TERMINATED
            and self.reason is None
        ):
            raise ValueError("operator verified stop requires a reason")

    @property
    def is_verified(self) -> bool:
        """True only for an observed stop with released resources."""
        if self.evidence_kind in {
            StopEvidenceKind.NONE,
            StopEvidenceKind.UNCONFIRMED_TIMEOUT,
        }:
            return False
        return self.execution_stopped is True and self.resources_released is True


@dataclass(slots=True)
class SubmissionIntent:
    """Durable submission record; capacity stays held while the state says so."""

    identity: SubmissionIdentity
    recorded_at: datetime
    updated_at: datetime
    request_digest: str
    output_stream_id: str | None = None
    execution_state: ExecutionState = ExecutionState.SUBMITTING
    cleanup_state: CleanupState = CleanupState.PENDING
    dispatched_at: datetime | None = None
    engine_request_id: str | None = None
    error_code: ExecutionErrorCode | None = None
    stop_evidence_kind: StopEvidenceKind = StopEvidenceKind.NONE
    stop_evidence_digest: str | None = None
    terminated_at: datetime | None = None
    generated_pcm_samples: int = 0
    has_staging_output: bool = False
    version: int = field(default=1)
    has_output_intervals: bool = False
    staging_result: StagingResult | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.validate()

    @property
    def refused_before_execution(self) -> bool:
        """True only for the terminal barrier fact that no execution was created.

        ``gateway_barrier_fenced`` is also the code used for a durable public Job
        cancellation fence. This terminal shape is written only by
        :meth:`refuse_for_cancellation`; generic ingress barrier rejections raise
        before an intent exists.
        """
        return (
            self.execution_state is ExecutionState.FAILED
            and self.cleanup_state is CleanupState.NOT_REQUIRED
            and self.error_code is ExecutionErrorCode.GATEWAY_BARRIER_FENCED
            and self.dispatched_at is None
            and self.engine_request_id is None
            and self.stop_evidence_kind is StopEvidenceKind.NONE
            and self.version == 1
        )

    def refuse_for_cancellation(self, *, at: datetime) -> SubmissionIntent:
        """Build the durable terminal fact for a submit the fence refused."""
        return SubmissionIntent(
            identity=self.identity,
            recorded_at=at,
            updated_at=at,
            request_digest=self.request_digest,
            output_stream_id=self.output_stream_id,
            execution_state=ExecutionState.FAILED,
            cleanup_state=CleanupState.NOT_REQUIRED,
            error_code=ExecutionErrorCode.GATEWAY_BARRIER_FENCED,
        )

    def validate_new(self) -> None:
        """create_submit never imports an already observed or cleaned-up execution."""
        if (
            self.execution_state is not ExecutionState.SUBMITTING
            or self.cleanup_state is not CleanupState.PENDING
            or self.dispatched_at is not None
            or self.engine_request_id is not None
            or self.error_code is not None
            or self.stop_evidence_kind is not StopEvidenceKind.NONE
            or self.stop_evidence_digest is not None
            or self.terminated_at is not None
            or self.generated_pcm_samples != 0
            or self.has_staging_output
            or self.staging_result is not None
            or self.has_output_intervals
            or type(self.version) is not int
            or self.version != 1
            or self.updated_at != self.recorded_at
        ):
            raise InvalidExecutionRequestError("create_submit requires a new unobserved intent")
        self.validate()

    def validate(self) -> None:
        """Enforce the contract's state, cleanup and dispatch-evidence matrix."""
        if not _DIGEST_PATTERN.match(self.request_digest):
            raise ValueError("request_digest must be sha256:<64 lowercase hex>")
        if (self.output_stream_id is None) != (self.identity.sample_rate_hz is None):
            raise ValueError("output_stream_id is required exactly when sample_rate_hz is set")
        ceiling = hard_output_ceiling_samples(
            max_output_audio_ms=self.identity.max_output_audio_ms,
            sample_rate_hz=self.identity.sample_rate_hz,
        )
        if (
            type(self.generated_pcm_samples) is not int
            or self.generated_pcm_samples < 0
            or (ceiling is None and self.generated_pcm_samples != 0)
            or (ceiling is not None and self.generated_pcm_samples > ceiling)
        ):
            raise ValueError("generated samples contradict the frozen output budget")
        if type(self.has_staging_output) is not bool:
            raise ValueError("staging presence must be a boolean fact")
        if self.staging_result is not None and (
            not isinstance(
                self.staging_result, ExecutionStagingResult | ExecutionAudioStagingResult
            )
            or not self.has_staging_output
            or self.staging_result.request_digest != self.request_digest
            or self.staging_result.reference.workspace_id != self.identity.workspace_id
            or not result_matches_output(
                self.staging_result,
                output_stream_id=self.output_stream_id,
                sample_rate_hz=self.identity.sample_rate_hz,
                generated_pcm_samples=self.generated_pcm_samples,
                has_output_intervals=self.has_output_intervals,
            )
        ):
            raise ValueError("staging receipt contradicts the original execution")
        if type(self.has_output_intervals) is not bool:
            raise ValueError("output interval presence must be a boolean fact")
        allowed = _CLEANUP_BY_STATE[self.execution_state]
        if self.cleanup_state not in allowed:
            raise ValueError(
                f"{self.execution_state} cannot use cleanup_state {self.cleanup_state}"
            )
        if self.execution_state is ExecutionState.SUBMITTING and self.dispatched_at is not None:
            raise ValueError("submitting intent records no dispatch time")
        dispatched_states = {
            ExecutionState.EXECUTING,
            ExecutionState.STOPPING,
            ExecutionState.SUCCEEDED,
        }
        if self.execution_state in dispatched_states and self.dispatched_at is None:
            raise ValueError(f"{self.execution_state} requires a dispatch time")
        if (
            self.execution_state is ExecutionState.ABORTED
            and self.dispatched_at is None
            and (
                self.stop_evidence_kind
                not in {
                    StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER,
                    StopEvidenceKind.OPERATOR_VERIFIED_INSTANCE_TERMINATED,
                }
                or self.stop_evidence_digest is None
                or self.terminated_at is None
            )
        ):
            raise ValueError("unobserved dispatch requires durable instance termination evidence")
        if self.execution_state is ExecutionState.FAILED:
            if self.error_code is None:
                raise ValueError("failed intent carries a stable error code")
            if self.cleanup_state is CleanupState.NOT_REQUIRED and (
                self.dispatched_at is not None
                or self.engine_request_id is not None
                or self.generated_pcm_samples != 0
                or self.has_staging_output
                or self.has_output_intervals
            ):
                raise ValueError(
                    "cleanup_state not_required requires no dispatch time, "
                    "no engine request, no generated output, no staging output "
                    "and no output interval"
                )
            if self.cleanup_state is CleanupState.COMPLETE and self.dispatched_at is None:
                raise ValueError("failed-with-cleanup intent requires a dispatch time")
        if self.execution_state is ExecutionState.SUCCEEDED:
            if self.error_code is not None:
                raise ValueError("successful intent carries no error code")
            if self.stop_evidence_kind not in SUCCESS_STOP_EVIDENCE_KINDS:
                raise ValueError("successful intent records a success stop proof")

    def mark_dispatched(self, engine_request_id: str, *, at: datetime) -> None:
        self.execution_state = ExecutionState.EXECUTING
        self.cleanup_state = CleanupState.PENDING
        self.dispatched_at = at
        self.engine_request_id = engine_request_id
        self._touch(at)

    def mark_realtime_tts_dispatched(self, *, at: datetime) -> None:
        """Preserve a possible native send without inventing the engine's request ID."""
        self.validate_new()
        self.execution_state = ExecutionState.EXECUTING
        self.dispatched_at = at
        self._touch(at)

    def mark_dispatch_unknown(self, *, at: datetime) -> None:
        """Keep capacity: the engine request may exist without a confirmation.

        Only this transition (and the generic post-dispatch quarantine) records
        ``engine_transport_unknown``; the code therefore always means "possibly
        dispatched, capacity still held, coordinate before retrying".
        """
        self.execution_state = ExecutionState.UNKNOWN_QUARANTINED
        self.cleanup_state = CleanupState.QUARANTINED
        self.dispatched_at = at
        self.error_code = ExecutionErrorCode.ENGINE_TRANSPORT_UNKNOWN
        self._touch(at)

    def mark_not_dispatched_failure(self, error_code: ExecutionErrorCode, *, at: datetime) -> None:
        """Record the ``not_required`` fact, never a stop or Scheduler budget release.

        Only an unsent reason may close an execution that never dispatched: a
        possibly-dispatched reason would claim capacity was released while the
        request may still exist, which is exactly the ambiguity this matrix
        removes.
        """
        if error_code not in UNSENT_EXECUTION_ERROR_CODES:
            raise InvalidExecutionRequestError(
                f"{error_code} cannot close an execution that never dispatched"
            )
        self.execution_state = ExecutionState.FAILED
        self.cleanup_state = CleanupState.NOT_REQUIRED
        self.dispatched_at = None
        self.engine_request_id = None
        self.error_code = error_code
        self.stop_evidence_kind = StopEvidenceKind.NONE
        self.stop_evidence_digest = None
        self._touch(at)

    def mark_stopping(self, *, at: datetime) -> None:
        self.execution_state = ExecutionState.STOPPING
        self.cleanup_state = CleanupState.PENDING
        self._touch(at)

    def apply_stop_evidence(
        self,
        evidence: VerifiedStopEvidence,
        *,
        terminal_state: ExecutionState,
        at: datetime,
        error_code: ExecutionErrorCode | None = None,
    ) -> None:
        """Apply a verified fact; the transaction port owns persistence and replay."""
        if evidence.submit_intent_id != self.identity.submit_intent_id:
            raise ValueError("stop evidence belongs to another submit intent")
        RecordStop(evidence, terminal_state, error_code)
        if self.execution_state.is_terminal:
            raise ExecutionCleanupPendingError("a terminal execution cannot be reversed")
        if self.dispatched_at is None and not (
            self.execution_state is ExecutionState.UNKNOWN_QUARANTINED
            and terminal_state is ExecutionState.ABORTED
            and evidence.evidence_kind
            in {
                StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER,
                StopEvidenceKind.OPERATOR_VERIFIED_INSTANCE_TERMINATED,
            }
        ):
            raise ExecutionCleanupPendingError("stop evidence requires a dispatched intent")
        if (
            self.execution_state is ExecutionState.UNKNOWN_QUARANTINED
            and terminal_state is not ExecutionState.ABORTED
        ):
            raise ExecutionCleanupPendingError("unknown execution needs abort or reconciliation")
        observed_at = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(
            microseconds=evidence.observed_at_us
        )
        earliest = self.dispatched_at or self.recorded_at
        if observed_at > at or observed_at < earliest or at < self.updated_at:
            raise ExecutionCleanupPendingError("stop observation contradicts execution time")
        if self.version >= _MAX_INT64:
            raise ExecutionCleanupPendingError("execution version is exhausted")
        self.execution_state = terminal_state
        self.cleanup_state = CleanupState.COMPLETE
        self.stop_evidence_kind = evidence.evidence_kind
        self.stop_evidence_digest = evidence.evidence_digest
        self.terminated_at = observed_at
        self.error_code = error_code
        self._touch(at)

    def complete_successfully(self, *, at: datetime) -> None:
        self.execution_state = ExecutionState.SUCCEEDED
        self.cleanup_state = CleanupState.COMPLETE
        self.stop_evidence_kind = StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
        self.error_code = None
        self._touch(at)

    def adopt_engine_observation(
        self,
        *,
        engine_request_id: str,
        engine_state: EngineObservedState,
        at: datetime,
        error_code: ExecutionErrorCode | None = None,
        dispatched_at: datetime | None = None,
    ) -> None:
        """Adopt an engine fact for a request the gateway already issued."""
        if self.dispatched_at is not None and dispatched_at not in {None, self.dispatched_at}:
            raise InvalidExecutionRequestError("observed dispatch time changes a frozen fact")
        if self.dispatched_at is None and dispatched_at is None:
            raise InvalidExecutionRequestError("engine observation has no actual dispatch time")
        self.dispatched_at = self.dispatched_at or dispatched_at
        self.engine_request_id = engine_request_id
        if engine_state is EngineObservedState.EXECUTING:
            self.execution_state = ExecutionState.EXECUTING
            self.cleanup_state = CleanupState.PENDING
            self.error_code = None
        elif engine_state is EngineObservedState.SUCCEEDED:
            self.execution_state = ExecutionState.SUCCEEDED
            self.cleanup_state = CleanupState.COMPLETE
            self.stop_evidence_kind = StopEvidenceKind.ENGINE_TERMINAL_RESPONSE
            self.error_code = None
        else:
            # A status alone does not prove the execution stopped and released its
            # resources. The query path therefore never adopts a failed status;
            # this branch needs the adapter's own stable reason instead of silently
            # borrowing the transport-unknown code.
            if error_code is None:
                raise InvalidExecutionRequestError("a failed engine fact needs its stable reason")
            self.execution_state = ExecutionState.FAILED
            self.cleanup_state = CleanupState.COMPLETE
            self.error_code = error_code
        self._touch(at)

    def _touch(self, at: datetime) -> None:
        self.version += 1
        self.updated_at = at
        self.validate()


@dataclass(frozen=True, slots=True)
class RecordStop:
    """Frozen record_stop request with one shared transition and replay rule."""

    evidence: VerifiedStopEvidence
    terminal_state: ExecutionState
    error_code: ExecutionErrorCode | None = None

    def __post_init__(self) -> None:
        if not self.evidence.is_verified:
            raise CancellationUnconfirmedError("stop evidence is not confirmed")
        if not self.terminal_state.is_terminal:
            raise InvalidExecutionRequestError("stop evidence requires a terminal state")
        if (self.terminal_state is ExecutionState.FAILED) != (self.error_code is not None):
            raise InvalidExecutionRequestError("only a failed stop requires an error code")
        if (
            self.terminal_state is ExecutionState.SUCCEEDED
            and self.evidence.evidence_kind not in SUCCESS_STOP_EVIDENCE_KINDS
        ):
            raise InvalidExecutionRequestError("success requires a terminal or undispatched proof")

    def apply(
        self,
        intent: SubmissionIntent,
        *,
        previous_evidence: VerifiedStopEvidence | None,
        at: datetime,
    ) -> SubmissionIntent:
        """Return the original replay or one new version, never partially mutate a caller."""
        if previous_evidence is not None:
            if (
                previous_evidence != self.evidence
                or intent.execution_state is not self.terminal_state
                or intent.error_code != self.error_code
                or intent.cleanup_state is not CleanupState.COMPLETE
                or intent.stop_evidence_digest != self.evidence.evidence_digest
            ):
                raise StopEvidenceConflictError("stop identity already has another complete fact")
            return intent
        updated = deepcopy(intent)
        updated.apply_stop_evidence(
            self.evidence,
            terminal_state=self.terminal_state,
            error_code=self.error_code,
            at=at,
        )
        return updated
