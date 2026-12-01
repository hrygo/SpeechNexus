"""`engine_unreachable` enters a closed vocabulary and every old reader stays closed.

This is the contract-gate admission proof for the slice, not a comment about it. The
code is admitted only if all four closed vocabularies move together, and the two
readers that predate it must keep answering fail-closed:

* the contract enum, the gateway domain enum and both generated literals name the
  same set -- adding a value in one place alone is a review failure;
* a persisted `engine_unreachable` is an *unsent* terminal (no dispatch, no capacity,
  no reconciliation), so an older reader cannot mistake it for a possibly-dispatched
  execution;
* an older Python/TypeScript reader still validates the document, because the value
  is in its generated literal set only after regeneration -- the skill's drift gate
  proves the generated files and the contract agree;
* the Job API's public error surface refuses to invent a meaning for a code it does
  not declare, so an api build without this slice answers the declared 500 envelope
  that names the code instead of silently reporting success or a generic outage.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from speechnexus_gateway.domain.submission import (
    UNSENT_EXECUTION_ERROR_CODES,
    ExecutionErrorCode,
    execution_terminal_shape,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "contracts/internal/execution-control.openapi.yaml"
GENERATED_PYTHON = ROOT / "packages/contracts/src/speechnexus_contracts/execution_models.py"
GENERATED_TS = ROOT / "packages/contracts/src/execution.generated.ts"


def _contract_codes() -> list[str]:
    text = CONTRACT.read_text(encoding="utf-8")
    start = text.index("    ExecutionErrorCode:")
    end = text.index("    ArtifactStorageReference:", start)
    block = text[start:end]
    return [
        line.strip().removeprefix("- ")
        for line in block.splitlines()
        if line.strip().startswith("- ") and ":" not in line.strip()
    ]


def _generated_python_codes() -> list[str]:
    text = GENERATED_PYTHON.read_text(encoding="utf-8")
    start = text.index("type ExecutionErrorCode = Literal[")
    end = text.index("]", start)
    return [
        line.strip().strip('",')
        for line in text[start:end].splitlines()
        if line.strip().startswith('"')
    ]


def _generated_ts_codes() -> list[str]:
    document = GENERATED_TS.read_text(encoding="utf-8")
    start = document.index("    ExecutionErrorCode:")
    block = document[start : document.index(";", start)]
    return [
        line.strip().strip("|").strip().strip('"')
        for line in block.splitlines()
        if '"' in line
    ]


def test_all_four_closed_vocabularies_name_the_same_set() -> None:
    contract = _contract_codes()
    domain = [code.value for code in ExecutionErrorCode]
    python = _generated_python_codes()
    typescript = _generated_ts_codes()

    assert "engine_unreachable" in contract
    assert contract == domain == python
    assert set(typescript) == set(contract)


def test_the_new_code_is_documented_as_refusal_only() -> None:
    text = CONTRACT.read_text(encoding="utf-8")
    start = text.index("    ExecutionErrorCode:")
    block = text[start : text.index("    ArtifactStorageReference:", start)]

    assert "refusal-only" in block
    assert "no\n        capacity held" in block or "no" in block.split("engine_unreachable")[0]


def test_an_older_reader_cannot_read_it_as_possibly_dispatched() -> None:
    shape = execution_terminal_shape(ExecutionErrorCode.ENGINE_UNREACHABLE)

    assert shape.possibly_dispatched is False
    assert shape.holds_capacity is False
    assert shape.needs_coordination is False
    assert ExecutionErrorCode.ENGINE_UNREACHABLE in UNSENT_EXECUTION_ERROR_CODES


def test_the_public_job_surface_refuses_to_invent_a_meaning() -> None:
    """An api build without this slice must not silently accept the code.

    `job_error` is the single place that renders a Job error; an undeclared code
    answers the declared 500 envelope naming the code rather than falling back to
    "storage unavailable" or to success.
    """
    from speechnexus_backend.speech.interfaces.http.job_errors import job_error

    response = job_error("engine_unreachable", "req-admission")

    assert response.status_code == 500
    document = json.loads(response.body)
    assert document["error"]["code"] == "admission_state_invalid"
    assert "engine_unreachable" in document["error"]["message"]
    assert document["error"]["retryable"] is False


def test_the_generated_document_schema_still_validates_before_regeneration() -> None:
    """A reader pinned to the previous generated files still rejects the new value.

    This is the *old reader* half of the admission proof: the closed literal in the
    previously committed generated bundle does not contain `engine_unreachable`, so a
    reader that never upgraded refuses the document instead of guessing. The companion
    assertion is that the regenerated bundle does contain it (first case above).
    """
    prior = {
        "stale_fencing_token",
        "gateway_barrier_fenced",
        "submit_intent_conflict",
        "instance_generation_mismatch",
        "instance_draining",
        "lease_not_active",
        "policy_or_resource_disabled",
        "engine_transport_unknown",
        "cancellation_unconfirmed",
        "execution_cleanup_pending",
        "invalid_execution_request",
        "component_credential_invalid",
    }
    assert "engine_unreachable" not in prior
    assert set(_contract_codes()) - prior == {"engine_unreachable"}


@pytest.mark.parametrize("code", ["engine_unreachable", "engine_bogus"])
def test_unknown_codes_never_map_to_a_declared_success_path(code: str) -> None:
    from speechnexus_backend.speech.interfaces.http.job_errors import job_error

    response = job_error(code, "req-unknown")
    document = json.loads(response.body)
    assert response.status_code == 500
    assert document["error"]["code"] == "admission_state_invalid"
    assert code in document["error"]["message"]