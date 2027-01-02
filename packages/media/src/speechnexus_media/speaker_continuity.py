"""Deterministic multi-speaker overlap detection and cosine merge suggestions."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from speechnexus_media.domain import MediaError


@dataclass(frozen=True, slots=True)
class SpeakerTurnSample:
    """One diarized speech turn with an optional acoustic speaker embedding."""

    speaker_id: str
    start_ms: int
    end_ms: int
    embedding: tuple[float, ...] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.speaker_id, str) or not self.speaker_id.strip():
            raise MediaError("speaker_id must be a non-empty string")
        if (
            type(self.start_ms) is not int
            or type(self.end_ms) is not int
            or self.start_ms < 0
            or self.end_ms <= self.start_ms
        ):
            raise MediaError("speaker turn requires 0 <= start_ms < end_ms")
        if self.embedding is not None and (
            len(self.embedding) == 0
            or not all(type(v) in (int, float) and math.isfinite(v) for v in self.embedding)
        ):
            raise MediaError("speaker embedding must contain finite numeric dimensions")


@dataclass(frozen=True, slots=True)
class OverlapWarning:
    """Interval where two or more distinct speakers talk simultaneously."""

    start_ms: int
    end_ms: int
    duration_ms: int
    speakers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SpeakerMergeSuggestion:
    """Candidate pair of diarization speaker labels with high embedding cosine similarity."""

    from_speaker: str
    to_speaker: str
    cosine_similarity: float


@dataclass(frozen=True, slots=True)
class SpeakerContinuityReport:
    """Cross-speaker overlap warnings and embedding-based merge suggestions."""

    overlap_warnings: tuple[OverlapWarning, ...]
    speaker_merge_suggestions: tuple[SpeakerMergeSuggestion, ...]


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for va, vb in zip(a, b, strict=True):
        dot += va * vb
        na += va * va
        nb += vb * vb
    denom = math.sqrt(na) * math.sqrt(nb)
    if denom <= 1e-12:
        return 0.0
    return max(-1.0, min(1.0, dot / denom))


def analyze_speaker_continuity(
    turns: Sequence[SpeakerTurnSample],
    *,
    min_overlap_ms: int = 120,
    merge_similarity_threshold: float = 0.86,
) -> SpeakerContinuityReport:
    """Detect overlapping multi-speaker speech and suggest high-similarity merges."""
    if type(min_overlap_ms) is not int or min_overlap_ms < 0:
        raise MediaError("min_overlap_ms must be a non-negative integer")
    if (
        type(merge_similarity_threshold) not in (int, float)
        or not 0.0 <= merge_similarity_threshold <= 1.0
    ):
        raise MediaError("merge_similarity_threshold must be between 0.0 and 1.0")

    # Sweep-line over start/end timestamps to find exact multi-speaker overlap intervals.
    events: list[tuple[int, int, str]] = []
    for turn in turns:
        events.append((turn.start_ms, 1, turn.speaker_id))
        events.append((turn.end_ms, -1, turn.speaker_id))
    events.sort(key=lambda item: (item[0], item[1], item[2]))

    active_counts: dict[str, int] = {}
    raw_overlaps: list[tuple[int, int, tuple[str, ...]]] = []
    idx = 0
    total_events = len(events)
    prev_time: int | None = None
    while idx < total_events:
        now_ms = events[idx][0]
        if prev_time is not None and now_ms > prev_time:
            active_speakers = tuple(sorted(spk for spk, cnt in active_counts.items() if cnt > 0))
            if len(active_speakers) >= 2:
                raw_overlaps.append((prev_time, now_ms, active_speakers))
        while idx < total_events and events[idx][0] == now_ms:
            _, delta, spk = events[idx]
            active_counts[spk] = active_counts.get(spk, 0) + delta
            if active_counts[spk] <= 0:
                active_counts.pop(spk, None)
            idx += 1
        prev_time = now_ms

    # Merge contiguous overlap intervals with identical speaker sets.
    warnings: list[OverlapWarning] = []
    for start_ms, end_ms, speakers in raw_overlaps:
        if warnings and warnings[-1].end_ms == start_ms and warnings[-1].speakers == speakers:
            prev = warnings[-1]
            warnings[-1] = OverlapWarning(
                start_ms=prev.start_ms,
                end_ms=end_ms,
                duration_ms=end_ms - prev.start_ms,
                speakers=speakers,
            )
        else:
            warnings.append(
                OverlapWarning(
                    start_ms=start_ms,
                    end_ms=end_ms,
                    duration_ms=end_ms - start_ms,
                    speakers=speakers,
                )
            )
    filtered_warnings = tuple(w for w in warnings if w.duration_ms >= min_overlap_ms)

    # Accumulate per-speaker embedding centroids (first-seen order determines canonical target).
    centroids: dict[str, list[float]] = {}
    counts: dict[str, int] = {}
    first_seen: dict[str, int] = {}
    for turn in turns:
        if turn.speaker_id not in first_seen:
            first_seen[turn.speaker_id] = turn.start_ms
        if turn.embedding is None:
            continue
        vec = centroids.get(turn.speaker_id)
        if vec is None:
            centroids[turn.speaker_id] = [float(v) for v in turn.embedding]
            counts[turn.speaker_id] = 1
        elif len(vec) == len(turn.embedding):
            for dim, val in enumerate(turn.embedding):
                vec[dim] += float(val)
            counts[turn.speaker_id] += 1

    for spk, vec in centroids.items():
        cnt = counts[spk]
        centroids[spk] = [v / cnt for v in vec]

    speakers_with_emb = sorted(centroids.keys(), key=lambda spk: (first_seen[spk], spk))
    suggestions: list[SpeakerMergeSuggestion] = []
    for i in range(len(speakers_with_emb)):
        for j in range(i + 1, len(speakers_with_emb)):
            target = speakers_with_emb[i]
            source = speakers_with_emb[j]
            sim = _cosine(centroids[target], centroids[source])
            if sim >= merge_similarity_threshold:
                suggestions.append(
                    SpeakerMergeSuggestion(
                        from_speaker=source,
                        to_speaker=target,
                        cosine_similarity=round(sim, 4),
                    )
                )
    suggestions.sort(key=lambda item: (-item.cosine_similarity, item.from_speaker, item.to_speaker))

    return SpeakerContinuityReport(
        overlap_warnings=filtered_warnings,
        speaker_merge_suggestions=tuple(suggestions),
    )
