"""Contract binding verification for the acoustic_voice HTTP surface."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from openapi_spec_validator import validate
from speechnexus_contracts import ContractValidationError
from speechnexus_contracts.acoustic_voice_http import (
    contract,
    validate_request,
    validate_response,
)

from tests.contract.test_binding_entrypoints import generator

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = json.loads((ROOT / "tests/fixtures/contracts/acoustic-voice-http.json").read_text())[
    "examples"
]
CONFIG = json.loads((ROOT / "contracts/bindings.json").read_text())["http_surfaces"][
    "acoustic_voice"
]


def test_acoustic_voice_surface_bundles_only_the_four_declared_operations() -> None:
    actual = contract()
    assert actual == generator().bundle_http_surface(CONFIG)
    validate(actual)
    assert set(actual["paths"]) == set(CONFIG["paths"])
    operations = {
        op["operationId"]
        for path_item in actual["paths"].values()
        for method, op in path_item.items()
        if method in ("get", "post")
    }
    assert operations == set(CONFIG["operations"])


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda item: item["id"])
def test_acoustic_voice_examples_validate_in_python(example: dict[str, Any]) -> None:
    value = copy.deepcopy(example["value"])
    if example["kind"] == "request":
        if example["valid"]:
            assert validate_request(example["operation"], value) is value
        else:
            with pytest.raises(ContractValidationError):
                validate_request(example["operation"], value)
    else:
        if example["valid"]:
            assert validate_response(example["operation"], example["status"], value) is value
        else:
            with pytest.raises(ContractValidationError):
                validate_response(example["operation"], example["status"], value)
    assert value == example["value"]
