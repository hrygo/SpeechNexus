"""Realtime preparation persists only the original, unobserved ASR submit."""

from typing import Any

import pytest

from speechnexus_gateway.application.realtime_stream_preparation import RealtimeStreamPreparation
from speechnexus_gateway.domain.fencing import BarrierRequest, IngressUnavailableError
from speechnexus_gateway.domain.realtime_stream import ASR_REALTIME_POOL_ID
from speechnexus_gateway.domain.submission import (
    CleanupState,
    ExecutionState,
    GatewayBarrierFencedError,
    InvalidExecutionRequestError,
    SubmissionIntent,
    SubmissionOutcomeUnknownError,
    SubmitIntentConflictError,
    SubmitRequest,
)
from tests.fake.execution import InMemorySubmissionLedger, fake_ingress
from tests.unit.gateway.test_submit_execution import NOW, identity_for


class PreparationLedger(InMemorySubmissionLedger):
    """Use the new-or-original contract of the production submit transaction."""

    drop_new_receipt = False
    refuse_for_cancellation = False
    add_attempts = 0

    def add(self, intent: SubmissionIntent, *, request_document: str) -> SubmissionIntent | None:
        self.add_attempts += 1
        existing = self.get(intent.identity.submit_intent_id)
        if existing is not None:
            if (
                existing.identity != intent.identity
                or existing.request_digest != intent.request_digest
            ):
                raise SubmitIntentConflictError
            return existing
        if self.refuse_for_cancellation:
            refused = intent.refuse_for_cancellation(at=NOW)
            self._intents[refused.identity.submit_intent_id] = refused
            return refused
        super().add(intent, request_document=request_document)
        if self.drop_new_receipt:
            raise SubmissionOutcomeUnknownError
        return None


def request_for(
    *,
    command_changes: dict[str, Any] | None = None,
    output_stream_id: str | None = None,
    **identity_changes: object,
) -> SubmitRequest:
    command = {
        "kind": "asr",
        "task_kind": "asr_realtime",
        "stage_role": "asr_review",
        "audio": {"stream_id": "connection-1", "stream_epoch": 1},
        **(command_changes or {}),
    }
    identity = identity_for(command, **({"pool_id": ASR_REALTIME_POOL_ID} | identity_changes))
    return SubmitRequest(identity, command, output_stream_id)


def test_prepare_persists_the_original_request_with_no_engine_or_output_fact() -> None:
    ledger = PreparationLedger(now=lambda: NOW)
    prepare = RealtimeStreamPreparation(fake_ingress(), ledger, now=lambda: NOW).prepare
    request = request_for()

    outcome = prepare(request)

    assert not outcome.idempotent_replay
    assert outcome.intent == ledger.get(request.identity.submit_intent_id)
    assert outcome.intent.execution_state is ExecutionState.SUBMITTING
    assert outcome.intent.cleanup_state is CleanupState.PENDING
    assert outcome.intent.version == 1
    assert outcome.intent.dispatched_at is None
    assert outcome.intent.engine_request_id is None
    assert outcome.intent.output_stream_id is None
    assert ledger.read_request(outcome.intent, max_document_bytes=4096) == request


def test_prepare_replays_the_original_after_a_lost_receipt_and_rejects_changed_identity() -> None:
    ledger = PreparationLedger(now=lambda: NOW)
    ledger.drop_new_receipt = True
    prepare = RealtimeStreamPreparation(fake_ingress(), ledger, now=lambda: NOW).prepare
    request = request_for()

    with pytest.raises(SubmissionOutcomeUnknownError):
        prepare(request)
    prepared = ledger.get(request.identity.submit_intent_id)
    assert prepared is not None

    ledger.refuse_for_cancellation = True
    replay = prepare(request)
    assert replay.idempotent_replay
    assert replay.intent == prepared
    with pytest.raises(SubmitIntentConflictError):
        prepare(request_for(stage_id="other-stage"))
    assert ledger.get(request.identity.submit_intent_id) == prepared


@pytest.mark.parametrize(
    "submission",
    [
        request_for(pool_id="asr-batch"),
        request_for(command_changes={"kind": "tts"}),
        request_for(command_changes={"task_kind": "asr_file"}),
        request_for(command_changes={"stage_role": "asr_batch"}),
        request_for(command_changes={"audio": {"storage": {}}}),
        request_for(
            command_changes={"audio": {"stream_id": "connection-1", "stream_epoch": 2**32}}
        ),
        request_for(command_digest="sha256:" + "0" * 64),
        request_for(output_stream_id="output-1", max_output_audio_ms=1000, sample_rate_hz=16000),
        request_for(voice_revision_id="voice-1"),
        request_for(gateway_id="another-gateway"),
    ],
)
def test_prepare_rejects_ineligible_input_before_persistence(submission: SubmitRequest) -> None:
    ledger = PreparationLedger(now=lambda: NOW)
    prepare = RealtimeStreamPreparation(fake_ingress(), ledger, now=lambda: NOW).prepare

    with pytest.raises(InvalidExecutionRequestError):
        prepare(submission)

    assert ledger.add_attempts == 0
    assert ledger.get(submission.identity.submit_intent_id) is None


def test_prepare_surfaces_a_durable_refusal_on_first_call_and_replay() -> None:
    ledger = PreparationLedger(now=lambda: NOW)
    ledger.refuse_for_cancellation = True
    prepare = RealtimeStreamPreparation(fake_ingress(), ledger, now=lambda: NOW).prepare
    request = request_for()

    for _ in range(2):
        with pytest.raises(GatewayBarrierFencedError):
            prepare(request)

    refused = ledger.get(request.identity.submit_intent_id)
    assert refused is not None
    assert refused.refused_before_execution


def test_prepare_requires_current_ingress_fence() -> None:
    ingress = fake_ingress(timeout_seconds=0.01)
    ledger = PreparationLedger(now=lambda: NOW)
    prepare = RealtimeStreamPreparation(ingress, ledger, now=lambda: NOW).prepare
    request = request_for()
    barrier = BarrierRequest(
        pool_id=ASR_REALTIME_POOL_ID,
        new_owner_scheduler_id="scheduler-new",
        min_accepted_fencing_token=request.identity.fencing_token + 1,
        abort_in_flight=False,
    )
    # A seal timed out behind a send, so the new floor exists only at ingress.
    with ingress.dispatch(request.identity), pytest.raises(IngressUnavailableError):
        ingress.seal(barrier, ledger)

    with pytest.raises(GatewayBarrierFencedError):
        prepare(request)

    assert ledger.get(request.identity.submit_intent_id) is None
