"""Bounded Job dispatch decisions; gateway transport and storage stay outside."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from speechnexus_backend.speech.domain.artifacts import is_result_artifact_identity
from speechnexus_backend.speech.domain.public_jobs import (
    JOB_KIND_PROFILES,
    DispatchableJobKind,
    JobLane,
)

DispatchState = Literal[
    "pending", "running", "cancelling", "succeeded", "failed", "cancelled", "expired"
]
GatewayOutcome = Literal["status", "not_found", "unknown", "rejected"]
ExecutionState = Literal[
    "submitting", "executing", "stopping", "succeeded", "failed", "aborted", "unknown_quarantined"
]
JobOutcome = Literal[
    "succeeded",
    "failed",
    "unknown",
    "idle",
    "claimed",
    "skipped",
    "exhausted",
    "timed_out",
    "deferred",
    "claim_lost",
]

_IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._:-]{1,126}[a-z0-9]\Z")


def _kinds_in_lanes(*lanes: JobLane) -> tuple[str, ...]:
    """The kinds whose ``JOB_KIND_PROFILES`` row names one of these lanes.

    The table order is the contract declaration order, so every dispatch tuple
    stays stable without a second spelling of the kinds.
    """
    return tuple(kind for kind, profile in JOB_KIND_PROFILES.items() if profile.lane in lanes)


# The default execution lane plans ASR and TTS only. Voice creation and
# generation Jobs are committed with a draft and run in their own lane, whose
# worker is the one configured for their engine adapter; the default queue must
# never claim one. A queue that opts into the voice lane still claims only the
# kinds its caller named. Lane membership is the table's column (#1047), not a
# second vocabulary here.
DISPATCHABLE_JOB_KINDS: tuple[str, ...] = _kinds_in_lanes("default")
VOICE_GENERATION_JOB_KINDS: tuple[str, ...] = _kinds_in_lanes("voice_generation")
# Validation measures a candidate revision in its own lane. It is admitted
# atomically like ASR/TTS but executes the existing ``voiceclone`` command, so
# it must not be conflated with the generation lane that produces a preview.
VOICE_VALIDATION_JOB_KINDS: tuple[str, ...] = _kinds_in_lanes("voice_validation")
VOICE_JOB_KINDS: tuple[str, ...] = (
    *VOICE_GENERATION_JOB_KINDS,
    *VOICE_VALIDATION_JOB_KINDS,
)
# Every kind a DispatchJob may represent, whether or not a queue claims it:
# exactly the kinds with a lane. ``voice_preview`` has none, so a queue can never
# select it, and no lane-less kind can be created at all -- submission refuses it
# (#1080). Assigning it a lane without adding the publish-side media mapping would
# fail at result publication (``application/results.py``), not at queue
# construction.
DISPATCHABLE_JOB_KIND_UNION: tuple[str, ...] = (
    *DISPATCHABLE_JOB_KINDS,
    *VOICE_JOB_KINDS,
)
# The narrow type of that union. It is declared in ``public_jobs`` beside the
# table because mypy cannot compute a ``Literal`` from runtime data; the lane
# tests hold it to ``DISPATCHABLE_JOB_KIND_UNION``. That equality guards the
# alias drifting on its own; it is not the only guard on a new laned kind.
DispatchJobKind = DispatchableJobKind


def parse_dispatch_kinds(value: str) -> tuple[str, ...]:
    """Parse a configured set of lanes for admission and dispatch."""
    if len(value) > 256:
        raise ValueError("Dispatch lane Job kinds must fit within 256 characters")
    selected = tuple(part.strip() for part in value.split(",") if part.strip())
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("Dispatch lane Job kinds must be a non-empty unique list")
    if any(kind not in DISPATCHABLE_JOB_KIND_UNION for kind in selected):
        raise ValueError("Dispatch lane Job kind is outside the dispatchable union")
    return selected


_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{1,62}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_REVISION = re.compile(r"[1-9][0-9]{0,18}\Z")
_TIMESTAMP = 253_402_300_799_999_999
_EXECUTION_STATES = frozenset(
    {
        "submitting",
        "executing",
        "stopping",
        "succeeded",
        "failed",
        "aborted",
        "unknown_quarantined",
    }
)


class DispatchUnavailableError(RuntimeError):
    """The dispatcher cannot read or persist authoritative facts safely."""


class DispatchConflictError(RuntimeError):
    """A public Job transition lost its status-version or state guard."""


class DispatchClaimLostError(DispatchConflictError):
    """The claimed lease was taken over or expired before a terminal write."""


class DispatchProtocolError(RuntimeError):
    """A gateway or stored document cannot be interpreted as the fixed contract."""


class DispatchRejectedError(DispatchProtocolError):
    """The gateway explicitly rejected the request with a stable error code."""

    def __init__(self, error_code: str) -> None:
        if not isinstance(error_code, str) or not _ERROR_CODE.fullmatch(error_code):
            raise DispatchProtocolError("Gateway returned an invalid error code") from None
        self.error_code = error_code
        super().__init__("Gateway rejected the execution request")


class DispatchRequestUnavailableError(RuntimeError):
    """The original canonical request is absent or has been redacted."""


def generated_audio_ms(status: Mapping[str, Any]) -> int | None:
    """Derive produced audio milliseconds from the durable output watermark.

    The gateway reports generated_pcm_samples from its interval ledger, and the
    contract defines the millisecond value as
    floor(generated_pcm_samples * 1000 / sample_rate_hz). A missing or malformed
    watermark yields no fact; this function never estimates one.
    """
    watermark = status.get("output_watermark")
    if not isinstance(watermark, Mapping):
        return None
    samples = watermark.get("generated_pcm_samples")
    rate = watermark.get("sample_rate_hz")
    if type(samples) is not int or type(rate) is not int:
        return None
    if samples < 0 or rate not in (16000, 24000, 48000):
        return None
    return samples * 1000 // rate


def identifier(value: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid dispatch identity")
    return value


def digest(value: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError("Invalid dispatch digest")
    return value


def submit_intent_identity(job_id: str) -> str:
    """One public Job maps to one stable gateway execution identity."""
    identifier(job_id)
    return "submit-" + hashlib.sha256(("public-job:" + job_id).encode()).hexdigest()[:48]


def result_artifact_identity(job_id: str, kind: DispatchJobKind) -> str:
    """One Job and kind publish one stable Artifact identity across replays."""
    identifier(job_id)
    if kind not in DISPATCHABLE_JOB_KIND_UNION:
        raise ValueError("Invalid result Job kind")
    minted = (
        "artifact-" + hashlib.sha256(f"public-job-result:{job_id}:{kind}".encode()).hexdigest()[:48]
    )
    if not is_result_artifact_identity(minted):
        # The read path recognizes the minted space to tell an uncommitted
        # publication apart from an identifier this API never issued.
        raise ValueError("Result Artifact identity is outside the minted space")
    return minted


def result_receipt_identity(job_id: str) -> str:
    """A repeat publication returns the same public receipt reference."""
    identifier(job_id)
    return "receipt-" + hashlib.sha256(f"public-job-receipt:{job_id}".encode()).hexdigest()[:48]


def result_object_key(workspace_id: str, artifact_id: str) -> str:
    """A workspace-scoped, stable object key; never derived from client bytes."""
    identifier(workspace_id)
    identifier(artifact_id)
    return f"private/artifacts/{workspace_id}/{artifact_id}"


@dataclass(frozen=True, slots=True)
class DispatchLimits:
    """Every bound is explicit; no caller may extend one request indefinitely."""

    batch_size: int = 8
    lease_ms: int = 30_000
    poll_seconds: float = 1.0
    submit_timeout_seconds: float = 5.0
    job_timeout_seconds: float = 600.0
    max_attempts: int = 5

    def __post_init__(self) -> None:
        for value, lower, ceiling in (
            (self.batch_size, 1, 32),
            (self.lease_ms, 1_000, 60_000),
            (self.max_attempts, 1, 20),
        ):
            if type(value) is not int or not lower <= value <= ceiling:
                raise ValueError("Invalid dispatch integer bound")
        for seconds, limit in (
            (self.poll_seconds, 30.0),
            (self.submit_timeout_seconds, 60.0),
            (self.job_timeout_seconds, 3_600.0),
        ):
            if (
                type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or not 0.01 <= seconds <= limit
            ):
                raise ValueError("Invalid dispatch time bound")


@dataclass(frozen=True, slots=True)
class DispatchJob:
    job_id: str
    workspace_id: str
    kind: DispatchJobKind
    state: DispatchState
    status_version: int
    created_at_us: int
    request_digest: str
    request_document: str = field(repr=False)

    def __post_init__(self) -> None:
        identifier(self.job_id)
        identifier(self.workspace_id)
        if self.kind not in DISPATCHABLE_JOB_KIND_UNION:
            raise ValueError("Invalid dispatch Job kind")
        if self.state not in (
            "pending",
            "running",
            "cancelling",
            "succeeded",
            "failed",
            "cancelled",
            "expired",
        ):
            raise ValueError("Invalid dispatch Job state")
        if type(self.status_version) is not int or self.status_version < 1:
            raise ValueError("Invalid dispatch status version")
        if type(self.created_at_us) is not int or not 0 <= self.created_at_us <= _TIMESTAMP:
            raise ValueError("Invalid dispatch creation time")
        digest(self.request_digest)
        if not isinstance(self.request_document, str):
            raise ValueError("Invalid dispatch request document")

    @property
    def deadline_us(self) -> int:
        return self.created_at_us + 3_600_000_000


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    job: DispatchJob
    worker_id: str
    claim_version: int
    lease_expires_at_us: int

    def __post_init__(self) -> None:
        identifier(self.worker_id)
        if type(self.claim_version) is not int or self.claim_version < 1:
            raise ValueError("Invalid dispatch claim version")
        if type(self.lease_expires_at_us) is not int or self.lease_expires_at_us < 1:
            raise ValueError("Invalid dispatch lease expiry")


@dataclass(frozen=True, slots=True)
class ExecutionSubmission:
    submit_intent_id: str
    body: Mapping[str, Any] = field(repr=False)

    def __post_init__(self) -> None:
        identifier(self.submit_intent_id)
        if not isinstance(self.body, Mapping) or not self.body:
            raise ValueError("Invalid execution submission")
        if self.body.get("submit_intent_id") != self.submit_intent_id:
            raise ValueError("Execution submission identity disagrees with its body")


@dataclass(frozen=True, slots=True)
class GatewayReply:
    outcome: GatewayOutcome
    status: Mapping[str, Any] | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if self.outcome == "status":
            if self.status is None or self.error_code is not None:
                raise ValueError("Gateway status requires exactly one status document")
            state = self.status.get("execution_state")
            if state not in _EXECUTION_STATES:
                raise DispatchProtocolError("Gateway returned an unknown execution state")
        elif self.status is not None:
            raise ValueError("Non-status gateway reply cannot carry a status")
        if self.error_code is not None and not _ERROR_CODE.fullmatch(self.error_code):
            raise DispatchProtocolError("Gateway returned an invalid error code")


@dataclass(frozen=True, slots=True)
class ResultReceipt:
    """A staging reference reply; it carries no execution state."""

    outcome: GatewayOutcome
    document: Mapping[str, Any] | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        if self.outcome == "status":
            if self.document is None or self.error_code is not None:
                raise ValueError("Receipt status requires exactly one document")
        elif self.document is not None:
            raise ValueError("Non-status receipt cannot carry a document")
        if self.error_code is not None and not _ERROR_CODE.fullmatch(self.error_code):
            raise DispatchProtocolError("Gateway returned an invalid error code")


@dataclass(frozen=True, slots=True)
class PublishedResult:
    artifact_id: str
    receipt_id: str
    # Validation publishes a complete public result alongside its report
    # Artifact; the dispatcher must use that exact document rather than a
    # generic terminal shape that could omit the report reference.
    result_json: str | None = None

    def __post_init__(self) -> None:
        identifier(self.artifact_id)
        identifier(self.receipt_id)
        if self.result_json is not None and (
            not isinstance(self.result_json, str) or not self.result_json
        ):
            raise ValueError("Invalid published result document")


@dataclass(frozen=True, slots=True)
class DispatchResult:
    job_id: str
    outcome: JobOutcome
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class DispatchBatch:
    claimed: int = 0
    succeeded: int = 0
    failed: int = 0
    unknown: int = 0
    skipped: int = 0
    deferred: int = 0
    lease_reclaimed: int = 0
    lease_lost: int = 0

    def count(self, result: DispatchResult) -> DispatchBatch:
        increments = {
            "succeeded": "succeeded",
            "failed": "failed",
            "exhausted": "failed",
            "timed_out": "failed",
            "unknown": "unknown",
            "idle": "skipped",
            "skipped": "skipped",
            "claimed": "skipped",
            "deferred": "deferred",
            "claim_lost": "lease_lost",
        }
        name = increments[result.outcome]
        return DispatchBatch(
            claimed=self.claimed,
            succeeded=self.succeeded + (name == "succeeded"),
            failed=self.failed + (name == "failed"),
            unknown=self.unknown + (name == "unknown"),
            skipped=self.skipped + (name == "skipped"),
            deferred=self.deferred + (name == "deferred"),
            lease_reclaimed=self.lease_reclaimed,
            lease_lost=self.lease_lost + (name == "lease_lost"),
        )


def _voice_draft_reference(job: DispatchJob) -> tuple[str, str]:
    """Return the draft and revision this voice Job's success must name.

    A creation Job owns the draft allocated beside it (``draft-<job>`` at
    revision 1). A generation Job names the draft it appends in
    ``draft_target``; ``PostgresPublicJobs.create_revision`` stores that
    append as the successor of ``expected_revision`` and moves the draft head
    onto it, so the success result must name the appended revision rather than
    the revision the request targeted.

    The stored request document must name the same voice kind as the Job row:
    every writer sets ``kind``, and a disagreement means the command and the
    authoritative Job identity describe different work.
    """
    try:
        document = json.loads(job.request_document)
    except ValueError, TypeError, RecursionError:
        raise DispatchProtocolError("Voice Job request document is not interpretable") from None
    if not isinstance(document, dict):
        raise DispatchProtocolError("Voice Job request document is not an object")
    if document.get("kind") != job.kind:
        raise DispatchProtocolError("Voice Job request kind disagrees with the Job kind")
    target = document.get("draft_target")
    if target is None:
        return "draft-" + job.job_id, "1"
    if (
        not isinstance(target, dict)
        or set(target) != {"id", "expected_revision"}
        or not isinstance(target["id"], str)
        or not isinstance(target["expected_revision"], str)
        or _REVISION.fullmatch(target["expected_revision"]) is None
    ):
        raise DispatchProtocolError("Voice Job draft target is outside the frozen contract")
    try:
        identifier(target["id"])
    except ValueError:
        raise DispatchProtocolError(
            "Voice Job draft target is outside the frozen contract"
        ) from None
    appended = int(target["expected_revision"]) + 1
    if appended >= 10**19:
        raise DispatchProtocolError("Voice Job draft revision is exhausted")
    return target["id"], str(appended)


def validate_voice_dispatch_request(job: DispatchJob) -> None:
    """Reject an unreadable voice request before any dispatch side effect.

    The stored command and the Job row must name one kind, and a generation
    command's draft target must be inside the frozen contract. The dispatcher
    calls this before it marks the Job running, submits to the gateway or
    publishes an Artifact, so a historical row that predates ``kind`` fails the
    Job explicitly instead of leaving an orphan Artifact and a permanently
    ``running`` Job. ``terminal_result`` still revalidates its own input.
    """
    if job.kind == "voice_validation":
        _validation_reference(job)
    elif job.kind in VOICE_GENERATION_JOB_KINDS:
        _voice_draft_reference(job)


def _validation_reference(job: DispatchJob) -> tuple[str, str]:
    """Return the candidate revision a validation Job measures.

    The validation intent freezes ``voice_draft_id``/``draft_revision`` in its
    ``input`` object; it never appends a revision, so it cannot use the
    generation ``draft_target`` shape.
    """
    try:
        document = json.loads(job.request_document)
    except ValueError, TypeError, RecursionError:
        raise DispatchProtocolError(
            "Validation Job request document is not interpretable"
        ) from None
    if not isinstance(document, dict):
        raise DispatchProtocolError("Validation Job request is not a JSON object")
    # An admitted Job stores the complete business command, whose ``validation``
    # block is the frozen candidate target. A legacy or test row may still carry
    # the public intent, where the same facts live under ``input``.
    if document.get("kind") == "voice_validation":
        facts = document.get("input")
        draft_id = facts.get("voice_draft_id") if isinstance(facts, dict) else None
        revision = facts.get("draft_revision") if isinstance(facts, dict) else None
    elif document.get("kind") == "voiceclone":
        facts = document.get("validation")
        draft_id = facts.get("draft_id") if isinstance(facts, dict) else None
        revision = facts.get("draft_revision") if isinstance(facts, dict) else None
    else:
        raise DispatchProtocolError("Validation Job request kind disagrees with the Job kind")
    if (
        not isinstance(draft_id, str)
        or not isinstance(revision, str)
        or _REVISION.fullmatch(revision) is None
    ):
        raise DispatchProtocolError("Validation Job draft target is outside the frozen contract")
    try:
        identifier(draft_id)
    except ValueError:
        raise DispatchProtocolError("Validation Job draft id is not an identifier") from None
    return draft_id, revision


def terminal_result(job: DispatchJob, artifact_id: str, receipt_id: str) -> str:
    """A public result carries only a stable artifact and receipt reference."""
    identifier(artifact_id)
    identifier(receipt_id)
    if job.kind in VOICE_GENERATION_JOB_KINDS:
        draft_id, revision = _voice_draft_reference(job)
        return json.dumps(
            {
                "kind": job.kind,
                "voice_draft_id": draft_id,
                "draft_revision": revision,
                "preview_artifact_ids": [artifact_id],
                "receipt_id": receipt_id,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
    key = "audio_artifact_id" if job.kind == "tts" else "transcript_artifact_id"
    return json.dumps(
        {"kind": job.kind, key: artifact_id, "receipt_id": receipt_id},
        separators=(",", ":"),
        ensure_ascii=False,
    )


def gateway_failure_code(status: Mapping[str, Any]) -> str:
    value = status.get("error_code")
    if isinstance(value, str) and _ERROR_CODE.fullmatch(value):
        return value
    return "execution_failed"


#: The stop-evidence kinds the coordination contract accepts as a verified stop.
#: ``none`` and ``unconfirmed_timeout`` are the two the ledger uses for "nothing was
#: proved", so neither may ever settle a Job whose execution reached the engine.
VERIFIED_STOP_EVIDENCE_KINDS: frozenset[str] = frozenset(
    {
        "engine_abort_ack",
        "engine_terminal_response",
        "instance_terminated_by_controller",
        "not_dispatched",
        "operator_verified_instance_terminated",
    }
)

#: The stop-evidence kinds that may close a ``succeeded`` execution and authorize release.
#: ``engine_terminal_response`` is the engine answering every dispatched request;
#: ``not_dispatched`` is the executing stage's own record that it issued none, so no work
#: was running. Every other kind describes a stop that was forced from outside, and a
#: reader that meets an unknown kind must reject rather than infer success.
SUCCESS_STOP_EVIDENCE_KINDS: frozenset[str] = frozenset(
    {
        "engine_terminal_response",
        "not_dispatched",
    }
)

#: The documented shape of a submit the durable fence refused before any dispatch.
_NO_EXECUTION_EVIDENCE = "none"


def verified_failure_evidence(status: Mapping[str, Any]) -> str | None:
    """Return the fact that makes one ``failed``/``aborted`` status settle a Job.

    A Job is a projection: its failure settles an admission lease and returns capacity,
    which only a verified stop or a provable non-dispatch may do. So this returns the
    evidence kind of exactly two contract shapes and ``None`` for everything else:

    * ``cleanup_state=complete`` with a verified stop evidence kind -- the gateway
      appended a stop row after the engine stopped, or the whole instance generation was
      terminated and its resources released;
    * ``cleanup_state=not_required``, ``stop_evidence_kind=none`` and no dispatch
      identity -- the submit was refused before any engine request existed.

    Anything else, including an ``aborted`` projection whose evidence is
    ``unconfirmed_timeout``, is not proof. The caller keeps the Job running and its lease
    held instead of projecting a failure it cannot back.
    """
    kind = status.get("stop_evidence_kind")
    cleanup = status.get("cleanup_state")
    if not isinstance(kind, str) or kind not in VERIFIED_STOP_EVIDENCE_KINDS:
        if (
            kind == _NO_EXECUTION_EVIDENCE
            and cleanup == "not_required"
            and status.get("dispatched_at") is None
            and status.get("engine_request_id") is None
        ):
            return _NO_EXECUTION_EVIDENCE
        return None
    return kind if cleanup == "complete" else None


__all__ = [
    "DISPATCHABLE_JOB_KINDS",
    "DISPATCHABLE_JOB_KIND_UNION",
    "VERIFIED_STOP_EVIDENCE_KINDS",
    "VOICE_GENERATION_JOB_KINDS",
    "VOICE_JOB_KINDS",
    "VOICE_VALIDATION_JOB_KINDS",
    "ClaimedJob",
    "DispatchBatch",
    "DispatchClaimLostError",
    "DispatchConflictError",
    "DispatchJob",
    "DispatchLimits",
    "DispatchProtocolError",
    "DispatchRejectedError",
    "DispatchRequestUnavailableError",
    "DispatchResult",
    "DispatchUnavailableError",
    "ExecutionSubmission",
    "GatewayReply",
    "PublishedResult",
    "ResultReceipt",
    "gateway_failure_code",
    "parse_dispatch_kinds",
    "result_artifact_identity",
    "result_object_key",
    "result_receipt_identity",
    "submit_intent_identity",
    "terminal_result",
    "validate_voice_dispatch_request",
    "verified_failure_evidence",
]
