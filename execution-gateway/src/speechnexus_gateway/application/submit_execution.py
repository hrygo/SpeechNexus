"""Submission and stop application service for the execution gateway.

An intent is written before any engine request, a repeated intent never
dispatches again, and an ambiguous dispatch stays quarantined while it keeps
holding capacity until verified stop evidence arrives.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime

from speechnexus_gateway.application.engine_reachability import EngineReachability
from speechnexus_gateway.application.generation_projector import LedgerGenerationProjector
from speechnexus_gateway.application.ingress import GatewayIngress
from speechnexus_gateway.application.observe_execution import check_gateway_scope
from speechnexus_gateway.domain.canonical import command_digest
from speechnexus_gateway.domain.observation import RecordExecutionObservation
from speechnexus_gateway.domain.ports import (
    CommittedExecutionStarter,
    EngineDispatchPort,
    EngineObservationPort,
    SubmissionLedger,
)
from speechnexus_gateway.domain.realtime_stream import (
    ASR_REALTIME_POOL_ID,
    requests_realtime_tts,
)
from speechnexus_gateway.domain.submission import (
    DispatchResult,
    EngineObservedState,
    ExecutionErrorCode,
    ExecutionState,
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    RecordStop,
    SubmissionIntent,
    SubmissionOutcomeUnknownError,
    SubmitIntentConflictError,
    SubmitRequest,
    VerifiedStopEvidence,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SubmissionOutcome:
    """Durable intent plus whether the caller replayed an existing submission."""

    intent: SubmissionIntent
    idempotent_replay: bool


class SubmitExecutionService:
    """Owns submit and stop facts; Scheduler owns capacity release."""

    def __init__(
        self,
        *,
        ledger: SubmissionLedger,
        ingress: GatewayIngress,
        dispatch: EngineDispatchPort,
        observation: EngineObservationPort,
        committed_execution: CommittedExecutionStarter | None = None,
        reachability: Callable[[], EngineReachability | None] | None = None,
        generation_projector: LedgerGenerationProjector | None = None,
        projected_instances: frozenset[str] = frozenset(),
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._ledger = ledger
        self._ingress = ingress
        self._dispatch = dispatch
        self._observation = observation
        self._committed_execution = committed_execution
        self._reachability = reachability
        self._generation_projector = generation_projector
        self._projected_instances = projected_instances
        self._now = now or (lambda: datetime.now(UTC))

    def submit(self, request: SubmitRequest) -> SubmissionOutcome:
        """Persist, then dispatch once; replays and conflicts never dispatch."""
        identity = request.identity
        check_gateway_scope(self._ingress, identity)
        if identity.pool_id == ASR_REALTIME_POOL_ID or requests_realtime_tts(request.command):
            raise InvalidExecutionRequestError("realtime execution requires stream preparation")
        digest = command_digest(request.command)
        if digest != identity.command_digest:
            raise InvalidExecutionRequestError(
                "command_digest does not match the canonical command"
            )

        existing = self._ledger.get(identity.submit_intent_id)
        if existing is not None:
            if existing.request_digest != request.request_digest:
                raise SubmitIntentConflictError(
                    "submit intent already exists with another effective request"
                )
            if existing.refused_before_execution:
                raise GatewayBarrierFencedError(
                    "a durable cancellation fence forbids creating this execution"
                )
            # query owns the conditional save when a delayed executing fact arrives.
            return SubmissionOutcome(
                intent=self.query(identity.submit_intent_id) or existing, idempotent_replay=True
            )

        with self._ingress.dispatch(identity):
            # Another caller may have persisted this identity while we waited for entry.
            existing = self._ledger.get(identity.submit_intent_id)
            if existing is not None:
                if existing.request_digest != request.request_digest:
                    raise SubmitIntentConflictError("submit intent has another effective request")
                if existing.refused_before_execution:
                    raise GatewayBarrierFencedError(
                        "a durable cancellation fence forbids creating this execution"
                    )
                return SubmissionOutcome(intent=existing, idempotent_replay=True)
            try:
                outcome = self._submit_new(request)
            except BaseException:
                self._discard_preparation(identity.submit_intent_id)
                raise

        # A long file task must not retain the ingress send lock. Only this
        # invocation's newly committed acceptance may reach the start callback.
        if outcome.idempotent_replay:
            return outcome
        if self._committed_execution is not None:
            if outcome.intent.execution_state is ExecutionState.EXECUTING:
                try:
                    self._committed_execution.start(outcome.intent)
                except Exception:
                    self._discard_preparation(identity.submit_intent_id)
                    raise SubmissionOutcomeUnknownError(
                        "the accepted execution must be queried by its original identity"
                    ) from None
            else:
                self._discard_preparation(identity.submit_intent_id)
        return outcome

    def _unreachable_engine_fact(self) -> EngineReachability | None:
        """The settled negative fact, or None when nothing is proven yet.

        Unknown is not a refusal: a cold monitor (``None``) and a stale reading are
        both "no fact", so the dispatch still runs and its own terminal judgement owns
        the outcome. Only a settled ``reachable is False`` refuses before sending.
        """
        if self._reachability is None:
            return None
        fact = self._reachability()
        if fact is None or fact.reachable:
            return None
        return fact

    def _discard_preparation(self, submit_intent_id: str) -> None:
        if self._committed_execution is not None:
            # Preparation cleanup cannot erase a commit ambiguity. Running
            # execution/resource cleanup still requires its original facts.
            with suppress(Exception):
                self._committed_execution.discard(submit_intent_id)

    def _submit_new(self, request: SubmitRequest) -> SubmissionOutcome:
        identity = request.identity
        if (
            self._generation_projector is not None
            and identity.instance_id in self._projected_instances
        ):
            self._generation_projector.verify_and_project(
                identity.instance_id,
                requested_generation=identity.instance_generation,
                requested_binding_revision_id=identity.binding_revision_id,
            )
        at = self._now()
        intent = SubmissionIntent(
            identity=identity,
            recorded_at=at,
            updated_at=at,
            request_digest=request.request_digest,
            output_stream_id=request.output_stream_id,
        )
        existing = self._ledger.add(intent, request_document=request.request_document)
        if existing is not None:
            if existing.refused_before_execution:
                # The fence fact is durable; no dispatch and no output stream exist.
                raise GatewayBarrierFencedError(
                    "a durable cancellation fence forbids creating this execution"
                )
            return SubmissionOutcome(intent=existing, idempotent_replay=True)
        unreachable = self._unreachable_engine_fact()
        if unreachable is not None:
            # A settled negative fact about the gateway's own configured endpoint is a
            # refusal, not a guess: nothing leaves this process, so the execution closes
            # as `failed`/`not_required` with no capacity held and no reconciliation. An
            # absent or stale-unknown fact is not a refusal -- only the real call decides.
            logger.warning(
                "refusing execution %s: engine %s:%s (instance %s generation %s) is unreachable",
                intent.identity.submit_intent_id,
                unreachable.address,
                unreachable.port,
                unreachable.instance_id,
                unreachable.instance_generation,
            )
            intent.mark_not_dispatched_failure(ExecutionErrorCode.ENGINE_UNREACHABLE, at=at)
            saved = self._ledger.record_execution_observation(
                RecordExecutionObservation.from_intent(intent, expected_version=1)
            )
            return SubmissionOutcome(intent=saved, idempotent_replay=False)
        outcome = self._dispatch.dispatch(intent)
        if outcome.result is DispatchResult.ACKNOWLEDGED:
            if outcome.engine_request_id is None:
                raise ValueError("acknowledged dispatch carries an engine request id")
            intent.mark_dispatched(outcome.engine_request_id, at=outcome.observed_at)
        elif outcome.result in {DispatchResult.REJECTED, DispatchResult.NOT_SENT}:
            # A deterministic pre-send refusal the gateway proved while it still
            # held the request. It is terminal and never retryable, and it must
            # stay distinguishable from every transport-unknown fallback. The
            # outcome classifies why the request never left: caller-invalid,
            # expired lease, or a disabled local resource.
            if outcome.error_code is None:
                raise ValueError("a deterministic dispatch outcome carries its reason code")
            intent.mark_not_dispatched_failure(outcome.error_code, at=outcome.observed_at)
        else:
            intent.mark_dispatch_unknown(at=outcome.observed_at)
        saved = self._ledger.record_execution_observation(
            RecordExecutionObservation.from_intent(intent, expected_version=1)
        )
        return SubmissionOutcome(intent=saved, idempotent_replay=False)

    def record_stop(
        self,
        evidence: VerifiedStopEvidence,
        *,
        terminal_state: ExecutionState = ExecutionState.ABORTED,
        error_code: ExecutionErrorCode | None = None,
    ) -> SubmissionIntent:
        """Persist stop and release facts atomically; Scheduler owns budget release."""
        return self._ledger.record_stop(RecordStop(evidence, terminal_state, error_code))

    def query(self, submit_intent_id: str) -> SubmissionIntent | None:
        """Read an intent, reconciling a quarantined one against the engine."""
        intent = self._ledger.get(submit_intent_id)
        if intent is None:
            return None
        check_gateway_scope(self._ingress, intent.identity)
        if intent.execution_state is not ExecutionState.UNKNOWN_QUARANTINED:
            return intent
        version = intent.version
        reconciled = self._reconcile(intent)
        if reconciled.version != version:
            return self._ledger.record_execution_observation(
                RecordExecutionObservation.from_intent(reconciled, expected_version=version)
            )
        return intent

    def _reconcile(self, intent: SubmissionIntent) -> SubmissionIntent:
        """Adopt an engine fact for the original identity; never dispatch again."""
        if intent.execution_state is not ExecutionState.UNKNOWN_QUARANTINED:
            return intent
        observation = self._observation.observe(intent)
        if observation is None:
            return intent
        if observation.state is not EngineObservedState.EXECUTING:
            # A status alone does not attest resource release. Only record_stop can
            # atomically persist verified terminal evidence and close the execution.
            return intent
        if intent.dispatched_at is None and observation.dispatched_at is None:
            return (
                intent  # An observed executing status does not reveal the original dispatch time.
            )
        intent.adopt_engine_observation(
            engine_request_id=observation.engine_request_id,
            engine_state=observation.state,
            at=self._now(),
            error_code=observation.error_code,
            dispatched_at=observation.dispatched_at,
        )
        return intent
