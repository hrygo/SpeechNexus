"""Deterministic 3D acoustic persona profile (warmth, brightness, pace).

Pure standard-library Goertzel spectral-band and amplitude-modulation analysis
used to characterize designed or cloned voice audio deterministically.
"""

from __future__ import annotations

import math
from array import array
from dataclasses import dataclass

from speechnexus_media.acoustic_health import DecodedMonoAudio, compute_frame_rms

_LOW_BAND_FREQS_HZ: tuple[float, ...] = (140.0, 220.0, 320.0, 460.0)
_MID_BAND_FREQS_HZ: tuple[float, ...] = (700.0, 1050.0, 1500.0, 2000.0)
_HIGH_BAND_FREQS_HZ: tuple[float, ...] = (2600.0, 3400.0, 4400.0, 5600.0)


@dataclass(frozen=True, slots=True)
class AcousticProfile3D:
    """Normalized [0.0, 1.0] acoustic dimensions for voice comparison cards."""

    warmth: float
    brightness: float
    pace: float


def _goertzel_power(
    samples: array[float], start: int, length: int, freq_hz: float, sample_rate_hz: int
) -> float:
    if freq_hz <= 0 or freq_hz >= sample_rate_hz * 0.49 or length < 8:
        return 0.0
    omega = (2.0 * math.pi * freq_hz) / sample_rate_hz
    coeff = 2.0 * math.cos(omega)
    q1 = 0.0
    q2 = 0.0
    end = start + length
    for idx in range(start, end):
        q0 = coeff * q1 - q2 + samples[idx]
        q2 = q1
        q1 = q0
    power = q1 * q1 + q2 * q2 - coeff * q1 * q2
    return max(0.0, power / (length * length))


def _clamp01(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 4)


def analyze_acoustic_profile(audio: DecodedMonoAudio) -> AcousticProfile3D:
    """Compute deterministic warmth, brightness, and pace in [0.0, 1.0]."""
    rms_values, frame_len = compute_frame_rms(audio.samples, audio.sample_rate_hz)
    if not rms_values:
        return AcousticProfile3D(warmth=0.0, brightness=0.0, pace=0.0)

    peak_rms = max(rms_values)
    if peak_rms < 1e-6:
        return AcousticProfile3D(warmth=0.0, brightness=0.0, pace=0.0)

    active_indices = [idx for idx, val in enumerate(rms_values) if val >= peak_rms * 0.12]
    if not active_indices:
        active_indices = list(range(len(rms_values)))

    # Sample up to 32 evenly spaced active frames for bounded O(1) runtime.
    stride = max(1, len(active_indices) // 32)
    sampled_frames = active_indices[::stride][:32]

    low_energy = 0.0
    mid_energy = 0.0
    high_energy = 0.0
    window_len = min(256, frame_len)
    sr = audio.sample_rate_hz
    total_samples = len(audio.samples)

    for frame_idx in sampled_frames:
        start = frame_idx * frame_len
        length = min(window_len, total_samples - start)
        if length < 16:
            continue
        for freq in _LOW_BAND_FREQS_HZ:
            low_energy += _goertzel_power(audio.samples, start, length, freq, sr)
        for freq in _MID_BAND_FREQS_HZ:
            mid_energy += _goertzel_power(audio.samples, start, length, freq, sr)
        for freq in _HIGH_BAND_FREQS_HZ:
            high_energy += _goertzel_power(audio.samples, start, length, freq, sr)

    total_band = low_energy + mid_energy + high_energy
    if total_band <= 1e-12:
        warmth = 0.5
        brightness = 0.5
    else:
        warmth = _clamp01((low_energy + 0.15 * mid_energy) / total_band)
        brightness = _clamp01((high_energy + 0.30 * mid_energy) / total_band)

    # Pace: count local amplitude-envelope syllable peaks per active second.
    # Smooth 20 ms RMS with 3-frame moving average to suppress pitch ripple.
    smoothed: list[float] = []
    n_rms = len(rms_values)
    for idx in range(n_rms):
        lo = max(0, idx - 1)
        hi = min(n_rms, idx + 2)
        smoothed.append(sum(rms_values[lo:hi]) / (hi - lo))

    syllable_threshold = peak_rms * 0.25
    peaks = 0
    last_peak_idx = -10
    for idx in range(1, n_rms - 1):
        val = smoothed[idx]
        if (
            val >= syllable_threshold
            and val >= smoothed[idx - 1]
            and val > smoothed[idx + 1]
            and idx - last_peak_idx >= 4  # >= 80 ms refractory spacing
        ):
            peaks += 1
            last_peak_idx = idx

    active_seconds = max(0.2, len(active_indices) * 0.02)
    syllables_per_sec = peaks / active_seconds
    # Map [1.0, 7.5] syllables/s monotonically into [0.0, 1.0].
    pace = _clamp01((syllables_per_sec - 1.0) / 6.5)

    return AcousticProfile3D(warmth=warmth, brightness=brightness, pace=pace)
