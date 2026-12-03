"""Keep the private retirement observation typed and out of cached responses."""

from __future__ import annotations

import pytest
from speechnexus_contracts import ContractValidationError
from speechnexus_contracts.realtime_tts_engine_http import validate_request, validate_response

OPERATION = "observeRealtimeTtsRetirement"
UNIT_ID = "rtt-" + "a" * 64


def test_native_retirement_requires_a_complete_original_unit_id() -> None:
    request = {"path": {"request_id": UNIT_ID}}
    assert validate_request(OPERATION, request) == request
    with pytest.raises(ContractValidationError):
        validate_request(OPERATION, {"path": {"request_id": UNIT_ID[:-1]}})


@pytest.mark.parametrize("retired", (True, False, None))
def test_native_retirement_keeps_the_three_observation_states(retired: bool | None) -> None:
    reply = {
        "body": {"request_id": UNIT_ID, "retired": retired},
        "headers": {"cache-control": "no-store"},
    }
    assert validate_response(OPERATION, 200, reply) == reply


def test_native_retirement_rejects_a_cacheable_or_unscoped_reply() -> None:
    body = {"request_id": UNIT_ID, "retired": True}
    with pytest.raises(ContractValidationError):
        validate_response(OPERATION, 200, {"body": body, "headers": {"cache-control": "max-age=5"}})
    with pytest.raises(ContractValidationError):
        validate_response(
            OPERATION,
            200,
            {"body": {"retired": True}, "headers": {"cache-control": "no-store"}},
        )
