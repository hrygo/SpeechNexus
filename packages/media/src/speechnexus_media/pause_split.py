"""Deterministic non-destructive silence pause-threshold sentence splitter."""

from __future__ import annotations

from dataclasses import dataclass

from speechnexus_media.acoustic_health import DecodedMonoAudio, compute_frame_rms
from speechnexus_media.domain import MediaError

_FRAME_MS = 20
_MICRO_GAP_FRAMES = 4  # bridge < 80 ms consonant stops inside one speech island


@dataclass(frozen=True, slots=True)
class PauseSplitSegment:
    """One detected speech island with its trailing pause and split decision."""

    id: str
    index: int
    start_ms: int
    end_ms: int
    pause_after_ms: int
    split_after: bool


@dataclass(frozen=True, slots=True)
class PauseSplitResult:
    """Preview result of applying a candidate silence pause threshold."""

    duration_ms: int
    vad_pause_threshold_ms: int
    split_count: int
    segments: tuple[PauseSplitSegment, ...]


def preview_pause_splits(
    audio: DecodedMonoAudio,
    *,
    vad_pause_threshold_ms: int = 500,
    min_segment_ms: int = 160,
) -> PauseSplitResult:
    """Segment speech islands and mark split boundaries where pause >= threshold."""
    if type(vad_pause_threshold_ms) is not int or not 100 <= vad_pause_threshold_ms <= 3000:
        raise MediaError("vad_pause_threshold_ms must be an integer between 100 and 3000")
    if type(min_segment_ms) is not int or not 40 <= min_segment_ms <= 5000:
        raise MediaError("min_segment_ms must be between 40 and 5000")

    rms_values, _frame_len = compute_frame_rms(audio.samples, audio.sample_rate_hz)
    if not rms_values:
        return PauseSplitResult(
            duration_ms=audio.duration_ms,
            vad_pause_threshold_ms=vad_pause_threshold_ms,
            split_count=0,
            segments=(),
        )

    sorted_rms = sorted(rms_values)
    noise_floor = sorted_rms[max(0, int(len(sorted_rms) * 0.10))]
    peak_rms = sorted_rms[-1]
    if peak_rms < 0.005:
        return PauseSplitResult(
            duration_ms=audio.duration_ms,
            vad_pause_threshold_ms=vad_pause_threshold_ms,
            split_count=0,
            segments=(),
        )

    threshold = max(noise_floor * 3.0, peak_rms * 0.10, 0.006)
    active = [val >= threshold for val in rms_values]

    # Bridge brief intra-word consonant pauses (< 80 ms) cleanly.
    n = len(active)
    idx = 0
    while idx < n:
        if not active[idx]:
            gap_start = idx
            while idx < n and not active[idx]:
                idx += 1
            gap_len = idx - gap_start
            if gap_start > 0 and idx < n and gap_len < _MICRO_GAP_FRAMES:
                for fill in range(gap_start, idx):
                    active[fill] = True
        else:
            idx += 1

    # Extract raw speech islands in ms.
    islands: list[tuple[int, int]] = []
    idx = 0
    while idx < n:
        if active[idx]:
            start_frame = idx
            while idx < n and active[idx]:
                idx += 1
            start_ms = start_frame * _FRAME_MS
            end_ms = min(audio.duration_ms, idx * _FRAME_MS)
            if end_ms - start_ms >= min_segment_ms:
                islands.append((start_ms, end_ms))
        else:
            idx += 1

    segments: list[PauseSplitSegment] = []
    split_count = 0
    for pos, (start_ms, end_ms) in enumerate(islands):
        if pos + 1 < len(islands):
            pause_after_ms = max(0, islands[pos + 1][0] - end_ms)
            split_after = pause_after_ms >= vad_pause_threshold_ms
            if split_after:
                split_count += 1
        else:
            pause_after_ms = max(0, audio.duration_ms - end_ms)
            split_after = False
        segments.append(
            PauseSplitSegment(
                id=f"seg-{pos + 1}",
                index=pos,
                start_ms=start_ms,
                end_ms=end_ms,
                pause_after_ms=pause_after_ms,
                split_after=split_after,
            )
        )

    return PauseSplitResult(
        duration_ms=audio.duration_ms,
        vad_pause_threshold_ms=vad_pause_threshold_ms,
        split_count=split_count,
        segments=tuple(segments),
    )
