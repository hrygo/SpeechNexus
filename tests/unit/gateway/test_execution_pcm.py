"""Receive real SNX1 wire bytes through the gateway PCM clock."""

import json
from pathlib import Path
from typing import Any

import pytest

from speechnexus_gateway.application.execution_pcm import PcmInputClock, PcmInputError

_SCHEMA = Path(__file__).resolve().parents[3] / "contracts/internal/execution-stream.schema.json"
_EPOCH = 0x01020304
_MAX_MESSAGE_BYTES = 1024
_PCM = b"\x34\x12\x00\x80"


@pytest.fixture(scope="module")
def stream_schema() -> dict[str, Any]:
    with _SCHEMA.open(encoding="utf-8") as source:
        schema: dict[str, Any] = json.load(source)
    return schema


def frame(schema: dict[str, Any], payload: bytes = _PCM, **overrides: bytes | int) -> bytes:
    layout = schema["x-speechnexus-binary-frame"]
    header = bytearray(layout["header_bytes"])
    values: dict[str, bytes | int] = {
        "stream_epoch": _EPOCH,
        "chunk_seq": 0,
        "start_sample": 0,
        "sample_count": len(payload) // 2,
        "payload_bytes": len(payload),
    }
    for field in layout["fields"]:
        name = field["name"]
        if name in overrides:
            value = overrides[name]
        elif "value_ascii" in field:
            value = field["value_ascii"].encode("ascii")
        elif "value" in field:
            value = field["value"]
        elif name == "frame_type":
            value = next(int(key) for key, kind in field["enum"].items() if kind == "input_pcm")
        else:
            value = values[name]
        width = field["bytes"]
        encoded = value if isinstance(value, bytes) else value.to_bytes(width, "big")
        assert len(encoded) == width
        start = field["offset"]
        header[start : start + width] = encoded
    return bytes(header) + payload


def test_mono_wire_frames_advance_the_clock_up_to_absolute_credit(
    stream_schema: dict[str, Any],
) -> None:
    clock = PcmInputClock(stream_epoch=_EPOCH, max_message_bytes=_MAX_MESSAGE_BYTES)
    assert (clock.accepted_samples, clock.next_chunk_seq) == (0, 0)
    assert clock.accept(frame(stream_schema), credit_samples=2) == _PCM

    payload = bytes(
        _MAX_MESSAGE_BYTES - stream_schema["x-speechnexus-binary-frame"]["header_bytes"]
    )
    second = frame(stream_schema, payload, chunk_seq=1, start_sample=2)
    assert len(second) == _MAX_MESSAGE_BYTES
    end_sample = 2 + len(payload) // 2
    assert clock.accept(second, credit_samples=end_sample) == payload
    assert (clock.accepted_samples, clock.next_chunk_seq) == (end_sample, 2)


@pytest.mark.parametrize(
    ("payload", "overrides", "credit", "code"),
    [
        pytest.param(_PCM, {"magic": b"BAD!"}, 4, "invalid_envelope", id="magic"),
        pytest.param(_PCM, {"version": 2}, 4, "invalid_envelope", id="version"),
        pytest.param(_PCM, {"frame_type": 2}, 4, "invalid_envelope", id="output-direction"),
        pytest.param(_PCM, {"flags": 1}, 4, "invalid_envelope", id="flags"),
        pytest.param(_PCM, {"stream_epoch": _EPOCH - 1}, 4, "stale_epoch", id="stale-epoch"),
        pytest.param(_PCM, {"stream_epoch": _EPOCH + 1}, 4, "stale_epoch", id="future-epoch"),
        pytest.param(_PCM, {"payload_bytes": 2}, 4, "invalid_envelope", id="declared-length"),
        pytest.param(b"", {}, 4, "sample_mismatch", id="empty-pcm"),
        pytest.param(b"\x00\x00\x00", {}, 4, "sample_mismatch", id="odd-payload"),
        pytest.param(_PCM, {"sample_count": 1}, 4, "sample_mismatch", id="sample-count"),
        pytest.param(_PCM, {"chunk_seq": 2}, 4, "chunk_gap", id="skipped-chunk"),
        pytest.param(_PCM, {"chunk_seq": 0}, 4, "chunk_gap", id="duplicate-chunk"),
        pytest.param(_PCM, {"start_sample": 3}, 5, "sample_mismatch", id="sample-gap"),
        pytest.param(_PCM, {"start_sample": 1}, 4, "sample_mismatch", id="sample-overlap"),
        pytest.param(_PCM, {}, 3, "credit_exceeded", id="absolute-credit"),
        pytest.param(bytes(_MAX_MESSAGE_BYTES), {}, 600, "invalid_envelope", id="message-limit"),
    ],
)
def test_rejected_frame_does_not_advance_sequence_or_samples(
    stream_schema: dict[str, Any],
    payload: bytes,
    overrides: dict[str, bytes | int],
    credit: int,
    code: str,
) -> None:
    clock = PcmInputClock(stream_epoch=_EPOCH, max_message_bytes=_MAX_MESSAGE_BYTES)
    clock.accept(frame(stream_schema), credit_samples=4)
    fields: dict[str, bytes | int] = {"chunk_seq": 1, "start_sample": 2}
    fields.update(overrides)
    invalid = frame(stream_schema, payload, **fields)

    with pytest.raises(PcmInputError) as refusal:
        clock.accept(invalid, credit_samples=credit)
    assert refusal.value.code == code
    assert refusal.value.code in stream_schema["$defs"]["StreamError"]["properties"]["code"]["enum"]
    assert (clock.accepted_samples, clock.next_chunk_seq) == (2, 1)
    assert clock.accept(frame(stream_schema, chunk_seq=1, start_sample=2), credit_samples=4) == _PCM


def test_truncated_header_is_rejected(stream_schema: dict[str, Any]) -> None:
    clock = PcmInputClock(stream_epoch=_EPOCH, max_message_bytes=_MAX_MESSAGE_BYTES)
    truncated = frame(stream_schema)[
        : stream_schema["x-speechnexus-binary-frame"]["header_bytes"] - 1
    ]
    with pytest.raises(PcmInputError) as refusal:
        clock.accept(truncated, credit_samples=2)
    assert refusal.value.code == "invalid_envelope"
    assert (clock.accepted_samples, clock.next_chunk_seq) == (0, 0)
