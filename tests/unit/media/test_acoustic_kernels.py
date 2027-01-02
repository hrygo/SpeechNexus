"""Deterministic unit & red-test verification for speechnexus_media acoustic kernels."""

from __future__ import annotations

import io
import math
import struct
import wave

import pytest

from speechnexus_media import (
    SpeakerTurnSample,
    analyze_acoustic_health,
    analyze_acoustic_profile,
    analyze_speaker_continuity,
    decode_wav_or_pcm16,
    preview_pause_splits,
)
from speechnexus_media.domain import MediaError, MediaLimitError


def _make_wav(
    samples_float: list[float], *, sample_rate_hz: int = 16000, channels: int = 1
) -> bytes:
    pcm = bytearray()
    for value in samples_float:
        clamped = max(-1.0, min(1.0, value))
        code = round(clamped * 32767.0)
        packed = struct.pack("<h", max(-32768, min(32767, code)))
        for _ in range(channels):
            pcm.extend(packed)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate_hz)
        handle.writeframes(bytes(pcm))
    return buf.getvalue()


def _sine_segment(
    duration_ms: int,
    *,
    freq_hz: float = 300.0,
    amp: float = 0.45,
    sr: int = 16000,
    mod_hz: float | None = None,
) -> list[float]:
    count = (sr * duration_ms) // 1000
    out: list[float] = []
    for idx in range(count):
        t = idx / sr
        env = 1.0
        if mod_hz is not None:
            env = 0.55 + 0.45 * math.sin(2.0 * math.pi * mod_hz * t)
        out.append(amp * env * math.sin(2.0 * math.pi * freq_hz * t))
    return out


def _silence(duration_ms: int, *, sr: int = 16000, noise_amp: float = 0.0005) -> list[float]:
    count = (sr * duration_ms) // 1000
    # Deterministic low-level LCG-free pseudo-dither via high-frequency sine beat
    return [noise_amp * math.sin(idx * 1.6180339) for idx in range(count)]


def test_clean_dry_studio_clip_passes_all_four_acoustic_health_checks() -> None:
    samples = _silence(100) + _sine_segment(1600, freq_hz=320.0, amp=0.45) + _silence(160)
    wav = _make_wav(samples)
    audio = decode_wav_or_pcm16(wav)
    report = analyze_acoustic_health(audio)

    assert report.overall_status == "pass"
    assert report.snr_passed is True
    assert report.snr_db >= 25.0
    assert report.peak_passed is True
    assert report.clipping_detected is False
    assert report.peak_dbtp <= -1.0
    assert report.rt60_status == "measured"
    assert report.rt60_s is not None and report.rt60_s <= 0.40
    assert report.rt60_passed is True
    assert report.speech_ratio_passed is True
    assert report.speech_ratio >= 0.75
    assert report.suggested_trim_start_ms >= 80
    assert report.suggested_trim_end_ms <= report.duration_ms - 100
    assert len(report.waveform_peaks) == 128


def test_red_test_clipped_signal_is_rejected_with_clipping_detected() -> None:
    # Full-scale square-ish alternating burst produces inter-sample clipping > 0 dBTP.
    clipped = (
        _silence(80) + [0.98 if (i // 2) % 2 == 0 else -0.98 for i in range(16000)] + _silence(80)
    )
    audio = decode_wav_or_pcm16(_make_wav(clipped))
    report = analyze_acoustic_health(audio)

    assert report.clipping_detected is True
    assert report.peak_passed is False
    assert report.peak_dbtp > -1.0
    assert report.overall_status == "reject"


def test_red_test_noisy_clip_fails_snr_and_continuous_tone_reports_unobserved_rt60() -> None:
    # High noise floor (0.12) vs modest voice (0.30) yields SNR well under 25 dB.
    noisy = (
        _silence(200, noise_amp=0.12)
        + _sine_segment(1200, amp=0.30)
        + _silence(200, noise_amp=0.12)
    )
    report_noisy = analyze_acoustic_health(decode_wav_or_pcm16(_make_wav(noisy)))
    assert report_noisy.snr_passed is False
    assert report_noisy.snr_db < 25.0
    assert report_noisy.overall_status == "warn"

    # Uninterrupted tone has zero post-speech decay tail -> honest insufficient_decay_tail.
    continuous = _sine_segment(1200, amp=0.4)
    report_cont = analyze_acoustic_health(decode_wav_or_pcm16(_make_wav(continuous)))
    assert report_cont.rt60_s is None
    assert report_cont.rt60_status == "insufficient_decay_tail"
    assert report_cont.rt60_passed is False


def test_decode_rejects_malformed_or_oversized_inputs() -> None:
    with pytest.raises(MediaError):
        decode_wav_or_pcm16(b"not-a-wav")
    with pytest.raises(MediaLimitError):
        decode_wav_or_pcm16(
            b"\x00" * 2048, media_type="audio/pcm", sample_rate_hz=16000, channels=1, max_bytes=1024
        )


def test_acoustic_profile_distinguishes_warm_bright_and_pace_monotonically() -> None:
    warm_audio = decode_wav_or_pcm16(
        _make_wav(_sine_segment(1500, freq_hz=260.0, amp=0.45, mod_hz=2.0))
    )
    bright_audio = decode_wav_or_pcm16(
        _make_wav(_sine_segment(1500, freq_hz=3400.0, amp=0.45, mod_hz=6.0))
    )

    warm_profile = analyze_acoustic_profile(warm_audio)
    bright_profile = analyze_acoustic_profile(bright_audio)

    assert warm_profile.warmth > bright_profile.warmth
    assert bright_profile.brightness > warm_profile.brightness
    assert bright_profile.pace > warm_profile.pace
    for dim in (
        warm_profile.warmth,
        warm_profile.brightness,
        warm_profile.pace,
        bright_profile.warmth,
        bright_profile.brightness,
        bright_profile.pace,
    ):
        assert 0.0 <= dim <= 1.0


def test_pause_split_threshold_is_monotonically_non_increasing() -> None:
    # Three speech islands separated by 340 ms and 640 ms pauses.
    samples = (
        _sine_segment(500, freq_hz=300.0)
        + _silence(340)
        + _sine_segment(500, freq_hz=300.0)
        + _silence(640)
        + _sine_segment(500, freq_hz=300.0)
    )
    audio = decode_wav_or_pcm16(_make_wav(samples))

    split_250 = preview_pause_splits(audio, vad_pause_threshold_ms=250)
    split_500 = preview_pause_splits(audio, vad_pause_threshold_ms=500)
    split_800 = preview_pause_splits(audio, vad_pause_threshold_ms=800)

    assert len(split_250.segments) == 3
    assert split_250.split_count == 2
    assert split_500.split_count == 1
    assert split_800.split_count == 0


def test_speaker_continuity_detects_overlaps_and_high_similarity_merges() -> None:
    turns = [
        SpeakerTurnSample("spk_a", 0, 2000, embedding=(0.9, 0.1, 0.0)),
        SpeakerTurnSample("spk_b", 1500, 3200, embedding=(0.0, 0.1, 0.99)),
        SpeakerTurnSample("spk_a_dup", 3500, 5000, embedding=(0.89, 0.12, 0.01)),
    ]
    report = analyze_speaker_continuity(turns)

    assert len(report.overlap_warnings) == 1
    assert report.overlap_warnings[0].start_ms == 1500
    assert report.overlap_warnings[0].end_ms == 2000
    assert report.overlap_warnings[0].speakers == ("spk_a", "spk_b")

    assert len(report.speaker_merge_suggestions) == 1
    suggestion = report.speaker_merge_suggestions[0]
    assert suggestion.from_speaker == "spk_a_dup"
    assert suggestion.to_speaker == "spk_a"
    assert suggestion.cosine_similarity >= 0.98
