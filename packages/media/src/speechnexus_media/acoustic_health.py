"""Deterministic acoustic health preflight and bounded WAV/PCM16LE decoding.

All computations rely exclusively on the Python standard library so every
runtime image can execute bounded dry-voice health checks without extra
native dependencies or non-deterministic sampling.
"""

from __future__ import annotations

import math
import struct
from array import array
from dataclasses import dataclass

from speechnexus_media.domain import MediaError, MediaLimitError

_DEFAULT_MAX_BYTES = 16 * 1024 * 1024
_DEFAULT_MAX_DURATION_MS = 300_000
_FRAME_MS = 20
_WAVEFORM_BUCKETS = 128
# 4-point windowed-sinc coefficients for 4x oversampled inter-sample True Peak
# at fractional offsets 0.25, 0.50, 0.75 between s[i] and s[i+1].
_SINC_OFFSETS: tuple[tuple[float, float, float, float], ...] = (
    (-0.0703125, 0.8671875, 0.2265625, -0.0234375),
    (-0.0625, 0.5625, 0.5625, -0.0625),
    (-0.0234375, 0.2265625, 0.8671875, -0.0703125),
)


@dataclass(frozen=True, slots=True)
class DecodedMonoAudio:
    """Normalized mono float samples in [-1.0, 1.0] paired with exact source clock."""

    sample_rate_hz: int
    channels: int
    duration_ms: int
    samples: array[float]
    raw_full_scale_clip: bool = False


@dataclass(frozen=True, slots=True)
class AcousticHealthReport:
    """Deterministic 4-grid acoustic health preflight result."""

    duration_ms: int
    sample_rate_hz: int
    channels: int
    snr_db: float
    peak_dbtp: float
    rt60_s: float | None
    rt60_status: str
    speech_ratio: float
    clipping_detected: bool
    snr_passed: bool
    peak_passed: bool
    rt60_passed: bool
    speech_ratio_passed: bool
    overall_status: str
    suggested_trim_start_ms: int
    suggested_trim_end_ms: int
    waveform_peaks: tuple[float, ...]


def _parse_wav_pcm16(raw: bytes) -> tuple[int, int, memoryview]:
    if len(raw) < 44 or raw[0:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise MediaError("expected RIFF/WAVE container")
    riff_size = struct.unpack_from("<I", raw, 4)[0]
    if riff_size + 8 > len(raw):
        raise MediaError("truncated RIFF/WAVE container")
    limit = min(len(raw), riff_size + 8)
    offset = 12
    fmt_seen = False
    data_view: memoryview | None = None
    channels = 0
    sample_rate_hz = 0
    bits_per_sample = 0
    view = memoryview(raw)
    while offset + 8 <= limit:
        chunk_id = raw[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", raw, offset + 4)[0]
        body_start = offset + 8
        body_end = body_start + chunk_size
        if body_end > limit:
            raise MediaError("truncated WAV chunk")
        if chunk_id == b"fmt ":
            if fmt_seen or chunk_size < 16:
                raise MediaError("invalid WAV fmt chunk")
            audio_format, channels, sample_rate_hz, _byte_rate, block_align, bits_per_sample = (
                struct.unpack_from("<HHIIHH", raw, body_start)
            )
            if audio_format != 1 or bits_per_sample != 16:
                raise MediaError("only uncompressed PCM16LE WAV is supported")
            if not 1 <= channels <= 8 or not 8000 <= sample_rate_hz <= 192000:
                raise MediaError("unsupported WAV sample rate or channel count")
            if block_align != channels * 2:
                raise MediaError("inconsistent WAV block alignment")
            fmt_seen = True
        elif chunk_id == b"data":
            if not fmt_seen or data_view is not None:
                raise MediaError("WAV data chunk out of order or duplicated")
            if chunk_size == 0 or chunk_size % (channels * 2) != 0:
                raise MediaError("WAV data chunk is empty or misaligned")
            data_view = view[body_start:body_end]
        offset = body_end + (chunk_size & 1)
    if not fmt_seen or data_view is None:
        raise MediaError("incomplete WAV container missing fmt or data chunk")
    return sample_rate_hz, channels, data_view


def decode_wav_or_pcm16(
    raw: bytes,
    *,
    media_type: str = "audio/wav",
    sample_rate_hz: int | None = None,
    channels: int | None = None,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    max_duration_ms: int = _DEFAULT_MAX_DURATION_MS,
) -> DecodedMonoAudio:
    """Decode bounded WAV or raw PCM16LE bytes into mono float samples."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        raise MediaError("audio payload must be bytes")
    raw_bytes = bytes(raw)
    if len(raw_bytes) == 0:
        raise MediaError("audio payload is empty")
    if len(raw_bytes) > max_bytes:
        raise MediaLimitError("encoded audio exceeded acoustic analysis byte budget")

    if media_type == "audio/wav":
        sr, ch, pcm_view = _parse_wav_pcm16(raw_bytes)
    elif media_type == "audio/pcm":
        if (
            type(sample_rate_hz) is not int
            or not 8000 <= sample_rate_hz <= 192000
            or type(channels) is not int
            or not 1 <= channels <= 8
        ):
            raise MediaError("raw PCM16LE requires valid sample_rate_hz and channels")
        if len(raw_bytes) % (channels * 2) != 0:
            raise MediaError("raw PCM16LE byte length is not frame-aligned")
        sr, ch, pcm_view = sample_rate_hz, channels, memoryview(raw_bytes)
    else:
        raise MediaError("unsupported media type for acoustic analysis")

    frame_count = len(pcm_view) // (ch * 2)
    if frame_count == 0:
        raise MediaError("audio payload contains zero frames")
    duration_ms = max(1, round(frame_count * 1000 / sr))
    if duration_ms > max_duration_ms:
        raise MediaLimitError("audio duration exceeded acoustic analysis duration budget")

    pcm_int16 = array("h")
    pcm_int16.frombytes(pcm_view)
    if struct.unpack("<H", b"\x01\x00")[0] != 1:  # pragma: no cover - big-endian host guard
        pcm_int16.byteswap()

    inv_scale = 1.0 / 32768.0
    raw_clip = False
    mono = array("d")
    if ch == 1:
        for sample in pcm_int16:
            if sample >= 32767 or sample <= -32768:
                raw_clip = True
            mono.append(sample * inv_scale)
    else:
        inv_ch = inv_scale / ch
        total = len(pcm_int16)
        for idx in range(0, total, ch):
            acc = 0
            for lane in range(ch):
                val = pcm_int16[idx + lane]
                if val >= 32767 or val <= -32768:
                    raw_clip = True
                acc += val
            mono.append(acc * inv_ch)

    return DecodedMonoAudio(
        sample_rate_hz=sr,
        channels=ch,
        duration_ms=duration_ms,
        samples=mono,
        raw_full_scale_clip=raw_clip,
    )


def _compute_true_peak(samples: array[float]) -> float:
    n = len(samples)
    if n == 0:
        return 0.0
    peak = 0.0
    for val in samples:
        a = abs(val)
        if a > peak:
            peak = a
    if n < 4:
        return peak
    for i in range(1, n - 2):
        s0 = samples[i - 1]
        s1 = samples[i]
        s2 = samples[i + 1]
        s3 = samples[i + 2]
        # Skip low-amplitude spans where 4x interpolation cannot beat current peak.
        if max(abs(s0), abs(s1), abs(s2), abs(s3)) * 1.42 <= peak:
            continue
        for c0, c1, c2, c3 in _SINC_OFFSETS:
            interp = abs(c0 * s0 + c1 * s1 + c2 * s2 + c3 * s3)
            if interp > peak:
                peak = interp
    return peak


def compute_frame_rms(samples: array[float], sample_rate_hz: int) -> tuple[list[float], int]:
    """Compute non-overlapping 20 ms frame RMS energies and frame step in samples."""
    frame_len = max(1, (sample_rate_hz * _FRAME_MS) // 1000)
    rms_values: list[float] = []
    n = len(samples)
    for start in range(0, n, frame_len):
        end = min(n, start + frame_len)
        count = end - start
        if count <= 0:
            continue
        sq = 0.0
        for idx in range(start, end):
            v = samples[idx]
            sq += v * v
        rms_values.append(math.sqrt(sq / count))
    return rms_values, frame_len


def _percentile(sorted_values: list[float], ratio: float) -> float:
    if not sorted_values:
        return 0.0
    pos = max(0.0, min(1.0, ratio)) * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(len(sorted_values) - 1, lo + 1)
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _estimate_rt60(
    rms_values: list[float], active_flags: list[bool], noise_floor: float
) -> tuple[float | None, str]:
    """Estimate RT60 from post-speech energy decay tails via T20 extrapolation."""
    n = len(rms_values)
    estimates: list[float] = []
    i = 0
    while i < n - 2:
        if active_flags[i] and not active_flags[i + 1]:
            start_rms = rms_values[i]
            if start_rms > max(noise_floor * 4.0, 0.015):
                # Measure how many 20 ms frames the energy takes to drop by 20 dB
                # (factor 0.1 in amplitude) after speech offset.
                target_20db = max(start_rms * 0.1, noise_floor * 1.25)
                tail_frames = 0
                reached = False
                max_scan = min(n - 1 - i, 75)  # up to 1.5 s tail
                for step in range(1, max_scan + 1):
                    # Abort decay scan if a new speech burst begins.
                    if step > 1 and rms_values[i + step] > rms_values[i + step - 1] * 1.6 + 0.01:
                        break
                    tail_frames = step
                    if rms_values[i + step] <= target_20db:
                        reached = True
                        break
                if reached and tail_frames >= 1:
                    # T20 * 3 -> RT60; an immediate 1-frame (<20 ms) drop is dry studio (~0.06 s).
                    t20_s = tail_frames * (_FRAME_MS / 1000.0)
                    estimates.append(min(3.0, round(t20_s * 3.0, 4)))
        i += 1
    if not estimates:
        return None, "insufficient_decay_tail"
    estimates.sort()
    median = estimates[len(estimates) // 2]
    return round(median, 3), "measured"


def _compute_waveform_peaks(
    samples: array[float], buckets: int = _WAVEFORM_BUCKETS
) -> tuple[float, ...]:
    n = len(samples)
    if n == 0:
        return ()
    count = min(buckets, n)
    out: list[float] = []
    for idx in range(count):
        start = (idx * n) // count
        end = max(start + 1, ((idx + 1) * n) // count)
        peak = 0.0
        for pos in range(start, end):
            v = abs(samples[pos])
            if v > peak:
                peak = v
        out.append(round(min(1.0, peak), 4))
    return tuple(out)


def analyze_acoustic_health(
    audio: DecodedMonoAudio,
    *,
    min_snr_db: float = 25.0,
    max_peak_dbtp: float = -1.0,
    max_rt60_s: float = 0.40,
    min_speech_ratio: float = 0.75,
) -> AcousticHealthReport:
    """Evaluate 4-grid acoustic health, trim bounds, and 128-bucket waveform peaks."""
    rms_values, _frame_len = compute_frame_rms(audio.samples, audio.sample_rate_hz)
    if not rms_values:
        raise MediaError("audio contains no analyzable frames")

    sorted_rms = sorted(rms_values)
    p10 = _percentile(sorted_rms, 0.10)
    p90 = _percentile(sorted_rms, 0.90)
    peak_rms = sorted_rms[-1]

    # SNR: compare 90th-percentile active energy against 10th-percentile noise floor.
    if peak_rms < 1e-6:
        snr_db = 0.0
    else:
        snr_raw = 20.0 * math.log10((p90 + 1e-6) / (p10 + 1e-6))
        snr_db = round(max(0.0, min(80.0, snr_raw)), 2)

    true_peak = _compute_true_peak(audio.samples)
    peak_dbtp = round(max(-96.0, min(6.0, 20.0 * math.log10(max(1e-5, true_peak)))), 2)
    clipping_detected = bool(audio.raw_full_scale_clip or peak_dbtp > max_peak_dbtp)

    activity_threshold = max(
        min(p10 * 2.2, peak_rms * 0.55),
        p10 * 1.35,
        peak_rms * 0.08,
        0.005,
    )
    active_flags = [val >= activity_threshold for val in rms_values]
    active_count = sum(1 for flag in active_flags if flag)
    speech_ratio = round(active_count / len(active_flags), 4)

    first_active = next((idx for idx, flag in enumerate(active_flags) if flag), 0)
    last_active = next(
        (idx for idx in range(len(active_flags) - 1, -1, -1) if active_flags[idx]),
        len(active_flags) - 1,
    )
    trim_start_ms = max(0, min(audio.duration_ms, first_active * _FRAME_MS))
    trim_end_ms = max(trim_start_ms, min(audio.duration_ms, (last_active + 1) * _FRAME_MS))
    if active_count == 0:
        trim_start_ms, trim_end_ms = 0, audio.duration_ms

    rt60_s, rt60_status = _estimate_rt60(rms_values, active_flags, p10)

    snr_passed = snr_db >= min_snr_db
    peak_passed = not clipping_detected and peak_dbtp <= max_peak_dbtp
    rt60_passed = rt60_s is not None and rt60_s <= max_rt60_s
    speech_ratio_passed = speech_ratio >= min_speech_ratio

    if clipping_detected or speech_ratio < 0.20 or audio.duration_ms < 500:
        overall_status = "reject"
    elif snr_passed and peak_passed and rt60_passed and speech_ratio_passed:
        overall_status = "pass"
    else:
        overall_status = "warn"

    return AcousticHealthReport(
        duration_ms=audio.duration_ms,
        sample_rate_hz=audio.sample_rate_hz,
        channels=audio.channels,
        snr_db=snr_db,
        peak_dbtp=peak_dbtp,
        rt60_s=rt60_s,
        rt60_status=rt60_status,
        speech_ratio=speech_ratio,
        clipping_detected=clipping_detected,
        snr_passed=snr_passed,
        peak_passed=peak_passed,
        rt60_passed=rt60_passed,
        speech_ratio_passed=speech_ratio_passed,
        overall_status=overall_status,
        suggested_trim_start_ms=trim_start_ms,
        suggested_trim_end_ms=trim_end_ms,
        waveform_peaks=_compute_waveform_peaks(audio.samples),
    )
