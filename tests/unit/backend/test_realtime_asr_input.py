import base64

import pytest

from speechnexus_backend.speech.interfaces.realtime_asr_input import (
    RealtimeAsrInput,
    RealtimeAsrInputError,
)


def _audio(pcm: bytes) -> str:
    return base64.b64encode(pcm).decode("ascii")


def _input(*, credit: int = 4, segment_ms: int = 6, duration_ms: int = 12) -> RealtimeAsrInput:
    return RealtimeAsrInput(
        sample_rate_hz=1000,
        max_input_chunk_ms=4,
        max_segment_ms=segment_ms,
        max_session_duration_ms=duration_ms,
        input_credit_samples=credit,
    )


@pytest.mark.parametrize(
    "invalid", ["", "ＡＡ==", "AA==", "AAB=", "AAA", "AAA===", "AAA=\n", "__8="]
)
def test_refuses_invalid_or_noncanonical_pcm_without_changing_buffer(invalid: str) -> None:
    ingress = _input()
    ingress.append(_audio(b"\x01\x02"))

    with pytest.raises(RealtimeAsrInputError, match="invalid_audio"):
        ingress.append(invalid)

    assert (ingress.accepted_through_sample, ingress.credit_samples) == (1, 4)
    assert ingress.commit().pcm == b"\x01\x02"


def test_refuses_chunk_limit_before_changing_accepted_watermark() -> None:
    ingress = _input(credit=12, segment_ms=12)

    with pytest.raises(RealtimeAsrInputError, match="realtime_chunk_limit"):
        ingress.append(_audio(b"\x01\x02" * 5))

    assert (ingress.accepted_through_sample, ingress.buffered_samples) == (0, 0)
    ingress.append(_audio(b"\x03\x04" * 4))
    assert ingress.commit().pcm == b"\x03\x04" * 4


def test_equal_base64_lengths_do_not_bypass_the_decoded_sample_limit() -> None:
    ingress = RealtimeAsrInput(
        sample_rate_hz=1000,
        max_input_chunk_ms=2,
        max_segment_ms=6,
        max_session_duration_ms=12,
        input_credit_samples=4,
    )
    allowed = _audio(b"\x01\x02" * 2)
    excessive = _audio(b"\x01\x02" * 3)
    assert len(allowed) == len(excessive)

    with pytest.raises(RealtimeAsrInputError, match="realtime_chunk_limit"):
        ingress.append(excessive)

    assert (ingress.accepted_through_sample, ingress.buffered_samples) == (0, 0)
    ingress.append(allowed)
    assert ingress.commit().end_sample == 2


def test_sample_credit_is_bounded_by_window_segment_and_session() -> None:
    ingress = _input(credit=3, segment_ms=5, duration_ms=6)
    assert ingress.credit_samples == 3
    with pytest.raises(RealtimeAsrInputError, match="realtime_backpressure"):
        ingress.append(_audio(b"\x01\x02" * 4))
    assert (ingress.accepted_through_sample, ingress.buffered_samples) == (0, 0)

    ingress.append(_audio(b"\x01\x02" * 3))
    assert ingress.credit_samples == 2
    with pytest.raises(RealtimeAsrInputError, match="realtime_backpressure"):
        ingress.append(_audio(b"\x01\x02" * 3))
    assert (ingress.accepted_through_sample, ingress.buffered_samples) == (3, 3)

    ingress.append(_audio(b"\x01\x02" * 2))
    assert ingress.credit_samples == 0
    assert ingress.commit().end_sample == 5
    assert ingress.credit_samples == 1
    ingress.append(_audio(b"\x03\x04"))
    ingress.clear()
    with pytest.raises(RealtimeAsrInputError, match="realtime_backpressure"):
        ingress.append(_audio(b"\x01\x02"))
    assert (ingress.accepted_through_sample, ingress.buffered_samples, ingress.credit_samples) == (
        6,
        0,
        0,
    )


def test_clear_preserves_public_position_and_commit_freezes_exact_pcm() -> None:
    ingress = _input()
    with pytest.raises(RealtimeAsrInputError, match="empty_audio_buffer"):
        ingress.commit()
    ingress.append(_audio(b"\x07\x08" * 2))
    ingress.clear()
    with pytest.raises(RealtimeAsrInputError, match="empty_audio_buffer"):
        ingress.commit()

    ingress.append(_audio(b"\xfe\xff" * 3))
    first = ingress.commit()
    ingress.append(_audio(b"\x00\x80"))
    second = ingress.commit()

    assert (first.segment_seq, first.start_sample, first.end_sample, first.pcm) == (
        0,
        2,
        5,
        b"\xfe\xff" * 3,
    )
    assert (second.segment_seq, second.start_sample, second.end_sample, second.pcm) == (
        1,
        5,
        6,
        b"\x00\x80",
    )
