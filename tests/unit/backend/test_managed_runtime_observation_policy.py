"""Native observation consumption must preserve the existing ready transaction."""

import json
from dataclasses import replace
from hashlib import sha256
from unittest.mock import AsyncMock, Mock

import pytest

from speechnexus_backend.ops.managed_runtime_observation import (
    ManagedPrepareEvidence,
    observe_managed_prepare,
)
from speechnexus_backend.speech.application.runtime_intents import RuntimeService
from speechnexus_backend.speech.domain.runtime_controller import ControllerObservation
from speechnexus_backend.speech.domain.runtime_intents import (
    RuntimeResult,
    runtime_timestamp_us,
    unknown,
)
from speechnexus_backend.speech.infrastructure.runtime_codec import request_to_wire
from speechnexus_backend.speech.infrastructure.runtime_observation_codec import (
    prepare_observation,
    readiness_to_document,
)
from tests.fake.runtime_observations import READINESS, RECORD

BINDING = replace(RECORD.request.binding, pool_id="tts-batch")
REQUEST = replace(RECORD.request, binding=BINDING)
RECORD = replace(
    RECORD, request=REQUEST, approved_plan=replace(RECORD.approved_plan, binding=BINDING)
)
NATIVE_TIME = "2026-10-23T12:00:00.500000Z"
NOW = runtime_timestamp_us(NATIVE_TIME) + 10_000
RECEIPT = replace(
    READINESS, binding=BINDING, verified_at_us=NOW - 1, expires_at_us=NOW + 30_000_000
)
NATIVE = {
    "image_digest": "sha256:" + "1" * 64,
    "template_digest": "sha256:" + "2" * 64,
    "controller_artifact_digest": "sha256:" + "3" * 64,
    "native_auth_kind": "vllm_api_key_v1",
    "observed_at": NATIVE_TIME,
}


def controller_response(*, include_native: bool = True) -> ControllerObservation:
    wire = request_to_wire(REQUEST)
    del wire["deadline_at"]
    wire.update(
        intent_state="succeeded",
        observed_instance_state="ready",
        created_at="2026-10-23T12:00:00.000000Z",
        updated_at="2026-10-23T12:00:00.501000Z",
    )
    if include_native:
        wire["native_runtime_evidence"] = NATIVE
    value = prepare_observation(wire)
    return ControllerObservation(value.observation, value.document)


def evidence() -> ManagedPrepareEvidence:
    response = controller_response()
    semantic = prepare_observation(json.loads(response.original_document))
    return ManagedPrepareEvidence(
        NATIVE["image_digest"],
        NATIVE["template_digest"],
        NATIVE["controller_artifact_digest"],
        "sha256:" + sha256(semantic.semantic_document.encode()).hexdigest(),
        readiness_to_document(RECEIPT),
    )


@pytest.mark.parametrize("failure", [None, "no-native", "digest", "expired", "receipt", "unknown"])
async def test_managed_prepare_requires_approved_evidence_and_preserves_original(
    failure: str | None,
) -> None:
    signed = evidence()
    response = controller_response(include_native=failure != "no-native")
    transactions = Mock()
    transactions.query_runtime_intent.return_value = RuntimeResult(
        "replayed", REQUEST.identity, RECORD
    )
    transactions.observe_runtime.return_value = (
        unknown(REQUEST.identity)
        if failure == "unknown"
        else RuntimeResult(
            "committed",
            REQUEST.identity,
            replace(
                RECORD,
                intent_state="succeeded",
                observation_document=response.original_document,
                readiness_document=signed.readiness_document,
            ),
        )
    )
    controller = Mock()
    controller.query = AsyncMock(return_value=response)
    if failure == "digest":
        signed = replace(signed, observation_digest="sha256:" + "0" * 64)
    if failure == "receipt":
        signed = replace(
            signed,
            readiness_document=readiness_to_document(
                replace(RECEIPT, instance_generation=REQUEST.instance_generation + 1)
            ),
        )
    result = await observe_managed_prepare(
        RuntimeService(transactions),
        controller,
        identity=REQUEST.identity,
        request_digest=RECORD.request_digest,
        instance_version=1,
        intent_version=RECORD.version,
        owner_id=RECORD.creator_id,
        evidence=signed,
        now_us=lambda: NOW + (301_000_000 if failure == "expired" else 0),
    )
    transactions.query_runtime_intent.assert_called_once_with(
        REQUEST.identity, request_digest=RECORD.request_digest
    )
    controller.submit.assert_not_called()
    if failure in ("no-native", "digest", "expired", "receipt"):
        assert result.outcome == "rejected"
        transactions.observe_runtime.assert_not_called()
    else:
        assert result.outcome == ("unknown" if failure == "unknown" else "committed")
        controller.query.assert_awaited_once_with(REQUEST)
        command = transactions.observe_runtime.call_args.args[0]
        assert command.original_document == response.original_document
        assert command.readiness == RECEIPT
        assert command.expected_instance_version == 1
