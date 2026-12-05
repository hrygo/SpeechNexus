"""Exercise runtime validation through the generated internal stream consumer."""

import json
from pathlib import Path
from typing import assert_type

import pytest
from speechnexus_contracts.execution_stream import parse
from speechnexus_contracts.execution_stream_models import StreamAsrPreviewReset, StreamOpen
from speechnexus_contracts.validation import ContractValidationError

_SOURCE = Path(__file__).resolve().parents[2] / "contracts/internal/execution-stream.schema.json"


@pytest.fixture
def stream_open() -> dict[str, object]:
    source = json.loads(_SOURCE.read_text(encoding="utf-8"))
    return dict(next(event for event in source["examples"] if event["type"] == "stream.open"))


def test_generated_consumer_parses_canonical_stream_open(stream_open: dict[str, object]) -> None:
    event = parse("ExecutionStreamControlEvent", stream_open)

    assert event is stream_open
    assert event["type"] == "stream.open"
    assert_type(event, StreamOpen)
    assert event["stream_epoch"] == 1


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"stream_epoch": 0}, id="invalid-epoch"),
        pytest.param({"unexpected": True}, id="unknown-field"),
        pytest.param({"input_kind": "text", "input_credit_samples": 0}, id="text-with-pcm"),
        pytest.param({"input_credit_codepoints": 1}, id="pcm-with-text-credit"),
    ],
)
def test_generated_consumer_rejects_invalid_stream_open(
    stream_open: dict[str, object], change: dict[str, object]
) -> None:
    with pytest.raises(ContractValidationError, match="Invalid ExecutionStreamControlEvent"):
        parse("ExecutionStreamControlEvent", {**stream_open, **change})


def test_generated_consumer_requires_preview_reset_identity_and_watermark() -> None:
    source = json.loads(_SOURCE.read_text(encoding="utf-8"))
    reset = dict(
        next(event for event in source["examples"] if event["type"] == "stream.asr.preview.reset")
    )

    event = parse("ExecutionStreamControlEvent", reset)
    assert event["type"] == "stream.asr.preview.reset"
    assert_type(event, StreamAsrPreviewReset)
    assert event["through_sample"] == reset["through_sample"]
    with pytest.raises(ContractValidationError, match="Invalid ExecutionStreamControlEvent"):
        parse("ExecutionStreamControlEvent", reset | {"through_sample": -1})
    reset.pop("attempt_id")
    with pytest.raises(ContractValidationError, match="Invalid ExecutionStreamControlEvent"):
        parse("ExecutionStreamControlEvent", reset)
