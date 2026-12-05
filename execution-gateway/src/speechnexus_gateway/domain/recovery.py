"""Uncertainty transitions and read-only projections; neither may issue engine work."""

import hashlib
import re
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal

from speechnexus_gateway.domain.canonical import canonical_json, command_digest
from speechnexus_gateway.domain.execution_results import (
    ExecutionAudioStagingResult,
    ExecutionStagingResult,
)
from speechnexus_gateway.domain.realtime_stream import ASR_REALTIME_POOL_ID, TTS_REALTIME_POOL_ID
from speechnexus_gateway.domain.submission import (
    HELD_EXECUTION_ERROR_CODES,
    CleanupState,
    ExecutionCleanupPendingError,
    ExecutionErrorCode,
    ExecutionState,
    InvalidExecutionRequestError,
    StopEvidenceKind,
    SubmissionIntent,
    SubmissionStoreError,
    VerifiedStopEvidence,
    contract_instant_text,
    hard_output_ceiling_samples,
)
from speechnexus_gateway.domain.terminal import (
    DispatchAttestation,
    EngineTerminalResponse,
    RealtimeTerminalHistory,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def observed_at_microseconds(value: datetime) -> int:
    """A contract instant as microseconds since the epoch, as transactions carry it."""
    if value.tzinfo is None:
        raise InvalidExecutionRequestError("observation instants must be timezone aware")
    delta = value.astimezone(UTC) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


class ExecutionObservationConflictError(SubmissionStoreError):
    code = "idempotency_conflict"
    recovery = "query_original"


@dataclass(frozen=True, slots=True)
class MarkExecutionUnknown:
    submit_intent_id: str
    reason_code: ExecutionErrorCode
    observed_at_us: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]", self.submit_intent_id):
            raise InvalidExecutionRequestError("invalid unknown-execution identity")
        if not isinstance(self.reason_code, ExecutionErrorCode):
            raise InvalidExecutionRequestError("unknown execution needs a stable reason code")
        if self.reason_code not in HELD_EXECUTION_ERROR_CODES:
            # A code that proves the request never left cannot describe an
            # execution whose dispatch outcome is unknown.
            raise InvalidExecutionRequestError(
                "an unknown execution needs a possibly-dispatched reason"
            )
        if type(self.observed_at_us) is not int or not 0 <= self.observed_at_us <= 2**53 - 1:
            raise InvalidExecutionRequestError("unknown observation needs a safe timestamp")

    @classmethod
    def for_intent(
        cls, intent: SubmissionIntent, *, reason_code: ExecutionErrorCode, at: datetime
    ) -> MarkExecutionUnknown:
        """Mark exactly the intent the caller still holds, at one bounded instant."""
        return cls(
            intent.identity.submit_intent_id,
            reason_code,
            observed_at_microseconds(at),
        )

    def apply(self, intent: SubmissionIntent, *, at: datetime) -> SubmissionIntent:
        if intent.identity.submit_intent_id != self.submit_intent_id:
            raise InvalidExecutionRequestError("unknown observation belongs to another execution")
        observed = _EPOCH + timedelta(microseconds=self.observed_at_us)
        if observed > at or observed < intent.recorded_at:
            raise InvalidExecutionRequestError("unknown observation contradicts execution time")
        if intent.execution_state.is_terminal:
            raise ExecutionCleanupPendingError("a terminal execution cannot become unknown")
        if intent.execution_state is ExecutionState.UNKNOWN_QUARANTINED:
            if intent.error_code != self.reason_code:
                raise ExecutionObservationConflictError("unknown execution has another reason")
            return intent
        if observed < intent.updated_at or at < intent.updated_at:
            raise InvalidExecutionRequestError("a stale observation cannot replace a newer fact")
        if intent.version >= 2**63 - 1:
            raise SubmissionStoreError("execution version is exhausted")
        updated = deepcopy(intent)
        updated.execution_state = ExecutionState.UNKNOWN_QUARANTINED
        updated.cleanup_state = CleanupState.QUARANTINED
        updated.error_code = self.reason_code
        # No engine fact was obtained. Keep the original request ID and dispatch time,
        # including None after a crash between committing intent and recording dispatch.
        updated._touch(at)
        return updated


@dataclass(frozen=True, slots=True)
class RejectExecutionBeforeEngine:
    """Release capacity when no engine request could have left this process.

    A file stage can discover, after acceptance but before the HTTP call, that the
    frozen content is structurally invalid. That is a deterministic refusal, not
    an unknown transport fact: the allocated request identity was never sent, so
    the execution closes as failed/not_required without stop evidence. Only the
    stage that still holds the request locally may construct this.
    """

    submit_intent_id: str
    reason_code: ExecutionErrorCode = ExecutionErrorCode.INVALID_EXECUTION_REQUEST

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]", self.submit_intent_id):
            raise InvalidExecutionRequestError("invalid rejected-execution identity")
        if self.reason_code is not ExecutionErrorCode.INVALID_EXECUTION_REQUEST:
            raise InvalidExecutionRequestError(
                "only a deterministic request refusal may close an unsent execution"
            )

    def apply(self, intent: SubmissionIntent, *, at: datetime) -> SubmissionIntent:
        if intent.identity.submit_intent_id != self.submit_intent_id:
            raise InvalidExecutionRequestError("rejection belongs to another execution")
        if (
            intent.execution_state is ExecutionState.FAILED
            and intent.cleanup_state is CleanupState.NOT_REQUIRED
        ):
            if intent.error_code is self.reason_code:
                return intent
            raise ExecutionObservationConflictError("execution already failed with another reason")
        if intent.execution_state.is_terminal:
            raise ExecutionObservationConflictError("a terminal execution cannot be rejected")
        if (
            intent.execution_state is not ExecutionState.EXECUTING
            or intent.cleanup_state is not CleanupState.PENDING
        ):
            raise ExecutionCleanupPendingError(
                "only an executing cleanup-pending request can be rejected before dispatch"
            )
        if (
            intent.staging_result is not None
            or intent.generated_pcm_samples != 0
            or intent.has_staging_output
            or intent.has_output_intervals
        ):
            raise ExecutionCleanupPendingError(
                "a request with output cannot be rejected before dispatch"
            )
        if intent.version >= 2**63 - 1:
            raise SubmissionStoreError("execution version is exhausted")
        updated = deepcopy(intent)
        updated.mark_not_dispatched_failure(self.reason_code, at=max(intent.updated_at, at))
        return updated


def execution_identity_fields(intent: SubmissionIntent) -> dict[str, object]:
    """Identity, deadline and dispatch facts every execution projection shares."""
    identity = intent.identity
    return {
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
        "deadline_at": contract_instant_text(identity.deadline_at),
        "dispatched_at": (
            None if intent.dispatched_at is None else contract_instant_text(intent.dispatched_at)
        ),
        "sample_rate_hz": identity.sample_rate_hz,
    }


def execution_state_fields(intent: SubmissionIntent) -> dict[str, object]:
    """State and evidence-kind facts, with the same substitution every route must serve."""
    return {
        "engine_request_id": intent.engine_request_id,
        "execution_state": intent.execution_state.value,
        "cleanup_state": intent.cleanup_state.value,
        "stop_evidence_kind": (
            "unconfirmed_timeout"
            if intent.execution_state is ExecutionState.UNKNOWN_QUARANTINED
            else intent.stop_evidence_kind.value
        ),
    }


def submission_response(intent: SubmissionIntent, *, idempotent_replay: bool) -> dict[str, object]:
    """The ``SubmitExecutionResponse`` shape for a recorded or replayed intent."""
    payload = execution_identity_fields(intent)
    payload.update(execution_state_fields(intent))
    payload.update(
        idempotent_replay=idempotent_replay,
        recorded_at=contract_instant_text(intent.recorded_at),
    )
    return payload


@dataclass(frozen=True, slots=True)
class AbortReceipt:
    """A durable receive and, independently, a consumed external-dispatch claim."""

    abort_request_digest: str
    received_at: datetime
    claim_state: Literal["received", "claimed"]
    claimed_at: datetime | None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.abort_request_digest):
            raise ValueError("invalid abort request digest")
        contract_instant_text(self.received_at)
        if self.claim_state == "received" and self.claimed_at is None:
            return
        if self.claim_state == "claimed" and self.claimed_at is not None:
            contract_instant_text(self.claimed_at)
            if self.claimed_at >= self.received_at:
                return
        raise ValueError("abort claim state and time disagree")

    def value(self) -> dict[str, object]:
        return {
            "abort_request_digest": self.abort_request_digest,
            "received_at": contract_instant_text(self.received_at),
            "claim_state": self.claim_state,
            "claimed_at": None
            if self.claimed_at is None
            else contract_instant_text(self.claimed_at),
        }


@dataclass(frozen=True, slots=True)
class AbortRecovery:
    """Result of one consistent read, never evidence of cancellation or release."""

    execution_request_digest: str
    document_state: Literal["verified", "redacted"]
    receipt: AbortReceipt | None

    def __post_init__(self) -> None:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.execution_request_digest):
            raise ValueError("invalid original execution request digest")
        if self.document_state not in {"verified", "redacted"}:
            raise ValueError("invalid original execution document state")
        if self.receipt is not None and not isinstance(self.receipt, AbortReceipt):
            raise ValueError("invalid abort receipt")

    def value(self) -> dict[str, object]:
        return {
            "execution_request_digest": self.execution_request_digest,
            "document_state": self.document_state,
            "receipt": None if self.receipt is None else self.receipt.value(),
        }


@dataclass(frozen=True, slots=True)
class ExecutionSnapshot:
    intent: SubmissionIntent
    # None means an older path did not observe abort recovery, not receipt absence.
    abort_recovery: AbortRecovery | None = None

    def __post_init__(self) -> None:
        if self.abort_recovery is not None and (
            not isinstance(self.abort_recovery, AbortRecovery)
            or self.abort_recovery.execution_request_digest != self.intent.request_digest
        ):
            raise ValueError("abort recovery belongs to another execution request")

    def status(self) -> dict[str, object]:
        intent = self.intent
        identity = intent.identity
        payload = execution_identity_fields(intent)
        payload.update(execution_state_fields(intent))
        payload.update(
            error_code=None if intent.error_code is None else intent.error_code.value,
            updated_at=contract_instant_text(intent.updated_at),
            output_watermark=None,
        )
        if self.abort_recovery is not None:
            payload["abort_recovery"] = self.abort_recovery.value()
        if intent.output_stream_id is not None:
            payload["output_watermark"] = {
                "output_stream_id": intent.output_stream_id,
                "generated_pcm_samples": intent.generated_pcm_samples,
                "sample_rate_hz": identity.sample_rate_hz,
                "hard_output_ceiling_samples": hard_output_ceiling_samples(
                    max_output_audio_ms=identity.max_output_audio_ms,
                    sample_rate_hz=identity.sample_rate_hz,
                ),
            }
        # A private staging key alone is not a complete immutable artifact reference.
        if intent.staging_result is not None:
            payload["staging_artifact_ref"] = intent.staging_result.value()["reference"]
        return payload

    def staging_response(self) -> dict[str, object]:
        """A separate version-aware projection; existing status fields stay compatible."""
        return {
            "submit_intent_id": self.intent.identity.submit_intent_id,
            "request_digest": self.intent.request_digest,
            "staging_result": (
                self.intent.staging_result.value()
                if isinstance(self.intent.staging_result, ExecutionStagingResult)
                else None
            ),
        }

    def audio_staging_response(self) -> dict[str, object]:
        """Audio has a separate view; the old JSON schema never sees audio fields."""
        return {
            "submit_intent_id": self.intent.identity.submit_intent_id,
            "request_digest": self.intent.request_digest,
            "staging_result": (
                self.intent.staging_result.value()
                if isinstance(self.intent.staging_result, ExecutionAudioStagingResult)
                else None
            ),
        }

    def response(self) -> dict[str, object]:
        status = self.status()
        status.pop("abort_recovery", None)
        return {"kind": "execution", "execution": status}


@dataclass(frozen=True, slots=True)
class InstanceTerminationEvidence:
    """Whole-instance termination facts reported by one trusted producer.

    ``process_exited`` and ``resources_released`` are two separate observations. A
    controller status, a failed reconcile, a timeout or a disconnect reports neither, so
    uncertain work keeps holding capacity instead of being reported as stopped.
    ``evidence_id`` identifies the source event; the execution ledger derives its own
    per-execution ID so one physical termination can cover every affected execution.
    """

    instance_id: str
    instance_generation: int
    evidence_id: str
    evidence_kind: StopEvidenceKind
    evidence_digest: str
    observed_at: datetime
    process_exited: bool
    resources_released: bool
    reason: str | None = None

    @property
    def is_complete(self) -> bool:
        """True only for a kind that covers a whole instance generation, both confirmed."""
        return (
            self.evidence_kind
            in {
                StopEvidenceKind.INSTANCE_TERMINATED_BY_CONTROLLER,
                StopEvidenceKind.OPERATOR_VERIFIED_INSTANCE_TERMINATED,
            }
            and self.process_exited is True
            and self.resources_released is True
        )


def whole_instance_stop_evidence(
    intent: SubmissionIntent, evidence: InstanceTerminationEvidence | None
) -> VerifiedStopEvidence | None:
    """Return verified stop evidence for ``intent``, or ``None`` when it is not proof.

    Evidence only closes the execution it actually covers: it must name the same instance
    generation the intent was admitted against, it must not predate the intent it is
    applied to, and it must confirm both the terminated process and the released
    resources. Anything less leaves the execution quarantined and holding capacity, and a
    caller must never turn "no answer" into stop evidence.
    """
    if evidence is None or not evidence.is_complete:
        return None
    identity = intent.identity
    if (evidence.instance_id, evidence.instance_generation) != (
        identity.instance_id,
        identity.instance_generation,
    ):
        return None
    if evidence.observed_at < intent.recorded_at:
        return None
    # Validate the source identity too: hashing must not hide malformed producer data.
    stop = VerifiedStopEvidence(
        evidence_id=evidence.evidence_id,
        submit_intent_id=identity.submit_intent_id,
        evidence_kind=evidence.evidence_kind,
        evidence_digest=evidence.evidence_digest,
        observed_at_us=observed_at_microseconds(evidence.observed_at),
        execution_stopped=True,
        resources_released=True,
        reason=evidence.reason,
    )
    # One physical termination can cover many executions. The append-only stop ledger
    # requires an execution-specific identity, stable across batches and restarts.
    # Keep the producer's digest and instant: deriving an identity adds no stop facts.
    evidence_key = canonical_json(
        ["whole-instance-stop/v1", evidence.evidence_id, identity.submit_intent_id]
    )
    return replace(
        stop,
        evidence_id="stop-instance-" + hashlib.sha256(evidence_key.encode("utf-8")).hexdigest(),
    )


class TerminalStopEvidenceUnavailableError(ExecutionCleanupPendingError):
    """No trusted engine terminal fact covers this execution, so it keeps its capacity."""


def undispatched_stop_evidence(
    intent: SubmissionIntent,
    attestation: DispatchAttestation | None,
) -> VerifiedStopEvidence | None:
    """Success evidence for an execution whose stage issued zero engine requests.

    This is the single place where "no engine request ever left this process" is decided.
    It returns evidence only when the owning stage recorded exactly zero dispatches; a run
    that dispatched anything keeps requiring ``engine_terminal_stop_evidence``, so this can
    never release capacity while work may still be running. The digest binds the execution
    identity, the zero dispatch count and one instant, and carries no engine-answer field.
    """
    if attestation is None or attestation.requests_dispatched != 0:
        return None
    identity = intent.identity.submit_intent_id
    observed_at_us = observed_at_microseconds(attestation.observed_at)
    digest = command_digest(
        [
            "no-engine-dispatch/v1",
            {
                "submit_intent_id": identity,
                "requests_dispatched": attestation.requests_dispatched,
                "responses_answered": attestation.responses_answered,
                "observed_at": contract_instant_text(attestation.observed_at),
            },
        ]
    )
    evidence_key = canonical_json(["no-engine-dispatch-stop/v1", identity])
    return VerifiedStopEvidence(
        evidence_id="stop-undispatched-"
        + hashlib.sha256(evidence_key.encode("utf-8")).hexdigest()[:48],
        submit_intent_id=identity,
        evidence_kind=StopEvidenceKind.NOT_DISPATCHED,
        evidence_digest=digest,
        observed_at_us=observed_at_us,
        execution_stopped=True,
        resources_released=True,
        reason=None,
    )


def engine_terminal_stop_evidence(
    intent: SubmissionIntent, terminal: EngineTerminalResponse | RealtimeTerminalHistory | None
) -> VerifiedStopEvidence | None:
    """Return per-execution success evidence, or ``None`` when nothing was attested.

    A missing fact, another execution, an undispatched execution or a fact that
    predates dispatch is never stop evidence. Realtime history attests the same
    fact over the sealed stage's complete native send inventory.
    """
    if terminal is None or terminal.submit_intent_id != intent.identity.submit_intent_id:
        return None
    if intent.dispatched_at is None or terminal.observed_at < intent.dispatched_at:
        return None
    if terminal.observed_at < intent.recorded_at:
        return None
    identity = intent.identity.submit_intent_id
    if isinstance(terminal, RealtimeTerminalHistory):
        if intent.identity.pool_id != terminal.pool_id:
            return None
        evidence_version = {
            ASR_REALTIME_POOL_ID: "realtime-asr-engine-terminal-response/v1",
            TTS_REALTIME_POOL_ID: "realtime-tts-engine-terminal-response/v1",
        }.get(terminal.pool_id)
        if evidence_version is None:
            return None
        digest = command_digest(
            [
                evidence_version,
                {
                    "submit_intent_id": identity,
                    "response_count": terminal.response_count,
                    "response_ids_digest": terminal.response_ids_digest,
                    "observed_at": contract_instant_text(terminal.observed_at),
                },
            ]
        )
    else:
        digest = command_digest(
            [
                "engine-terminal-response/v1",
                {
                    "submit_intent_id": identity,
                    "response_ids": list(terminal.response_ids),
                    "observed_at": contract_instant_text(terminal.observed_at),
                },
            ]
        )
    # One execution has one terminal fact, so one stable per-execution evidence identity.
    evidence_key = canonical_json(["engine-terminal-stop/v1", identity])
    return VerifiedStopEvidence(
        evidence_id="stop-terminal-"
        + hashlib.sha256(evidence_key.encode("utf-8")).hexdigest()[:48],
        submit_intent_id=identity,
        evidence_kind=StopEvidenceKind.ENGINE_TERMINAL_RESPONSE,
        evidence_digest=digest,
        observed_at_us=observed_at_microseconds(terminal.observed_at),
        execution_stopped=True,
        resources_released=True,
        reason=None,
    )
