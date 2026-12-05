"""Exercise realtime ASR credit and segment commits with SNX1 PCM frames."""

from typing import Any

import pytest

from speechnexus_gateway.application.execution_pcm import PcmInputError
from speechnexus_gateway.application.realtime_asr_pcm import RealtimeAsrPcm
from tests.unit.gateway.test_execution_pcm import _EPOCH, frame
from tests.unit.gateway.test_execution_pcm import stream_schema as stream_schema


def _pcm() -> RealtimeAsrPcm:
    return RealtimeAsrPcm(
        stream_epoch=_EPOCH,
        max_message_bytes=1024,
        proposed_credit_samples=2,
        buffer_capacity_samples=6,
        max_segment_samples=4,
        max_total_samples=9,
    )


def test_credit_rolls_with_accepted_samples_and_stops_at_buffer_and_total_bounds(
    stream_schema: dict[str, Any],
) -> None:
    pcm = _pcm()
    assert (pcm.accepted_samples, pcm.credit_samples) == (0, 2)
    for chunk_seq, credit in enumerate((4, 6, 6)):
        pcm.accept(frame(stream_schema, chunk_seq=chunk_seq, start_sample=2 * chunk_seq))
        assert (pcm.accepted_samples, pcm.credit_samples) == (2 * (chunk_seq + 1), credit)

    pcm.commit(0, 1, 4)
    with pytest.raises(PcmInputError) as refusal:
        pcm.accept(frame(stream_schema, chunk_seq=3, start_sample=6))
    assert refusal.value.code == "credit_exceeded"
    assert (pcm.accepted_samples, pcm.credit_samples) == (6, 6)

    pcm.finish_segment()
    assert (pcm.accepted_samples, pcm.credit_samples) == (6, 8)
    pcm.accept(frame(stream_schema, chunk_seq=3, start_sample=6))
    assert (pcm.accepted_samples, pcm.credit_samples) == (8, 9)
    pcm.accept(frame(stream_schema, b"\x16\x00", chunk_seq=4, start_sample=8))
    assert (pcm.accepted_samples, pcm.credit_samples) == (9, 9)


def test_commit_freezes_exact_bytes_across_frames_and_releases_skipped_prefix(
    stream_schema: dict[str, Any],
) -> None:
    pcm = _pcm()
    first = b"\x11\x00\x22\x00"
    second = b"\x33\x00\x44\x00"
    third = b"\x55\x00\x66\x00"
    pcm.accept(frame(stream_schema, first))
    pcm.accept(frame(stream_schema, second, chunk_seq=1, start_sample=2))
    committed = pcm.commit(0, 1, 3)

    with pytest.raises(PcmInputError) as duplicate:
        pcm.commit(0, 1, 3)
    assert duplicate.value.code == "chunk_gap"
    with pytest.raises(PcmInputError) as concurrent:
        pcm.commit(1, 3, 4)
    assert concurrent.value.code == "invalid_envelope"

    pcm.accept(frame(stream_schema, third, chunk_seq=2, start_sample=4))
    pcm.finish_segment()
    assert committed == b"\x22\x00\x33\x00"
    with pytest.raises(PcmInputError) as released:
        pcm.commit(1, 2, 4)
    assert released.value.code == "sample_mismatch"
    assert pcm.commit(1, 3, 6) == b"\x44\x00" + third


@pytest.mark.parametrize(
    ("segment_seq", "start_sample", "end_sample", "code"),
    [
        pytest.param(1, 0, 4, "chunk_gap", id="sequence-gap"),
        pytest.param(0, 2, 2, "sample_mismatch", id="empty-span"),
        pytest.param(0, -1, 2, "sample_mismatch", id="before-start"),
        pytest.param(0, 0, 5, "sample_mismatch", id="segment-limit"),
        pytest.param(0.0, 0, 4, "invalid_envelope", id="noninteger-sequence"),
        pytest.param(0, 0, 4.0, "invalid_envelope", id="noninteger-span"),
    ],
)
def test_invalid_commit_leaves_the_next_valid_commit_available(
    stream_schema: dict[str, Any],
    segment_seq: int,
    start_sample: int,
    end_sample: int,
    code: str,
) -> None:
    pcm = _pcm()
    for chunk_seq in range(3):
        pcm.accept(frame(stream_schema, chunk_seq=chunk_seq, start_sample=2 * chunk_seq))

    with pytest.raises(PcmInputError) as refusal:
        pcm.commit(segment_seq, start_sample, end_sample)
    assert refusal.value.code == code
    assert len(pcm.commit(0, 0, 4)) == 8


def test_commit_rejects_samples_covered_only_by_credit(stream_schema: dict[str, Any]) -> None:
    pcm = _pcm()
    pcm.accept(frame(stream_schema))
    assert (pcm.accepted_samples, pcm.credit_samples) == (2, 4)

    with pytest.raises(PcmInputError) as refusal:
        pcm.commit(0, 1, 4)
    assert refusal.value.code == "sample_mismatch"
    assert len(pcm.commit(0, 0, 2)) == 4


@pytest.mark.parametrize(("capacity", "total", "initial_credit"), [(4, 9, 4), (6, 3, 3)])
def test_initial_credit_is_clamped_to_capacity_and_admitted_total(
    capacity: int, total: int, initial_credit: int
) -> None:
    pcm = RealtimeAsrPcm(
        stream_epoch=_EPOCH,
        max_message_bytes=1024,
        proposed_credit_samples=10,
        buffer_capacity_samples=capacity,
        max_segment_samples=4,
        max_total_samples=total,
    )
    assert pcm.credit_samples == initial_credit
