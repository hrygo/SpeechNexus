"""Pure-stdlib domain models and deterministic kernels for workbench studio flows.

Covers two-layer flat dubbing scripts + SRT timecoding, meeting bookmarks and
offline-capable structured minutes extraction, and intranet-grounded assistant
citations + dubbing handoff text segmentation.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from speechnexus_backend.workbench.domain.assistant import AssistantTurn
from speechnexus_backend.workbench.domain.versions import InvalidVersionChangeError

BookmarkKind = Literal["highlight", "action_item", "decision", "risk"]
KnowledgeScope = Literal["project_transcripts", "sealed_meetings", "pronunciation_lexicon"]
LlmSummaryStatus = Literal["ready", "pending", "disabled", "failed"]

VALID_BOOKMARK_KINDS = frozenset({"highlight", "action_item", "decision", "risk"})
VALID_KNOWLEDGE_SCOPES = frozenset(
    {"project_transcripts", "sealed_meetings", "pronunciation_lexicon"}
)

_TIMED_SPEAKER_LINE = re.compile(
    r"^\s*(?:\[(?P<mm>\d{1,3}):(?P<ss>\d{2})\])?\s*(?P<speaker>[^:\n：]{1,40})\s*[:：]\s*(?P<text>.+?)\s*$"
)
_SENTENCE_SPLIT = re.compile(r"(?<=[。！？])\s*|(?<=[.!?])\s+|\n+")


@dataclass(frozen=True, slots=True)
class PhonemeOverride:
    span: str
    pinyin: str

    def __post_init__(self) -> None:
        if not 1 <= len(self.span.strip()) <= 64 or not 1 <= len(self.pinyin.strip()) <= 64:
            raise InvalidVersionChangeError("invalid phoneme override")


@dataclass(frozen=True, slots=True)
class EmphasisSpan:
    start: int
    end: int
    level: Literal["moderate", "strong"]

    def __post_init__(self) -> None:
        if (
            type(self.start) is not int
            or type(self.end) is not int
            or self.start < 0
            or self.end <= self.start
            or self.level not in {"moderate", "strong"}
        ):
            raise InvalidVersionChangeError("invalid emphasis span")


@dataclass(frozen=True, slots=True)
class DubbingSegmentAnnotation:
    speaking_rate: float = 1.0
    prosody_stability: float = 0.75
    pause_after_ms: int = 300
    phoneme_overrides: tuple[PhonemeOverride, ...] = ()
    emphasis_spans: tuple[EmphasisSpan, ...] = ()

    def __post_init__(self) -> None:
        if not math.isfinite(self.speaking_rate) or not 0.5 <= self.speaking_rate <= 2.0:
            raise InvalidVersionChangeError("speaking_rate must be in [0.5, 2.0]")
        if not math.isfinite(self.prosody_stability) or not 0.0 <= self.prosody_stability <= 1.0:
            raise InvalidVersionChangeError("prosody_stability must be in [0.0, 1.0]")
        if type(self.pause_after_ms) is not int or not 0 <= self.pause_after_ms <= 5000:
            raise InvalidVersionChangeError("pause_after_ms must be in [0, 5000]")
        if len(self.phoneme_overrides) > 64 or len(self.emphasis_spans) > 64:
            raise InvalidVersionChangeError("too many dubbing segment annotations")


@dataclass(frozen=True, slots=True)
class DubbingScriptRecord:
    id: str
    project_id: str
    chapter_id: str
    title: str
    status: Literal["draft", "ready", "exporting"]
    revision: int
    segment_count: int
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DubbingSegmentRecord:
    id: str
    script_id: str
    chapter_id: str
    ordinal: int
    revision: int
    status: Literal["pending", "generating", "ready", "stale", "failed"]
    text: str
    voice_id: str
    voice_revision: int
    model: str
    model_binding_id: str
    model_binding_revision: int
    annotation: DubbingSegmentAnnotation
    take_count: int
    latest_speech_job_id: str | None
    saved_asset_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class DubbingScriptDetailRecord:
    script: DubbingScriptRecord
    segments: tuple[DubbingSegmentRecord, ...]


@dataclass(frozen=True, slots=True)
class DubbingTakeRecord:
    take_id: str
    segment_id: str
    segment_revision: int
    speech_job_id: str
    status: Literal["queued", "generating", "ready"]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DubbingSrtCue:
    index: int
    segment_id: str
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class DubbingSrtDocument:
    script_id: str
    title: str
    revision: int
    total_duration_ms: int
    srt_text: str
    cues: tuple[DubbingSrtCue, ...]


def _format_srt_timestamp(ms: int) -> str:
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def estimate_segment_speech_ms(text: str, *, speaking_rate: float) -> int:
    """Deterministic speech duration estimate based on CJK + Latin syllable weight."""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    latin_words = len(re.findall(r"[A-Za-z0-9]+", text))
    other = max(0, len(text.strip()) - cjk - sum(len(w) for w in re.findall(r"[A-Za-z0-9]+", text)))
    # ~4.2 CJK chars/sec (~238 ms/char), ~2.6 Latin words/sec (~385 ms/word)
    base_ms = cjk * 238.0 + latin_words * 385.0 + other * 45.0
    rate = max(0.5, min(2.0, speaking_rate))
    return max(600, round(base_ms / rate))


def build_dubbing_srt(detail: DubbingScriptDetailRecord) -> DubbingSrtDocument:
    """Build deterministic millisecond-timed SRT cues from ordered dubbing segments."""
    ordered = sorted(detail.segments, key=lambda seg: (seg.ordinal, seg.id))
    cursor_ms = 0
    cues: list[DubbingSrtCue] = []
    blocks: list[str] = []
    for idx, seg in enumerate(ordered, start=1):
        duration_ms = estimate_segment_speech_ms(
            seg.text, speaking_rate=seg.annotation.speaking_rate
        )
        start_ms = cursor_ms
        end_ms = start_ms + duration_ms
        clean_text = seg.text.strip()
        cues.append(
            DubbingSrtCue(
                index=idx,
                segment_id=seg.id,
                start_ms=start_ms,
                end_ms=end_ms,
                text=clean_text,
            )
        )
        ts_line = f"{_format_srt_timestamp(start_ms)} --> {_format_srt_timestamp(end_ms)}"
        blocks.append(f"{idx}\n{ts_line}\n{clean_text}\n")
        cursor_ms = end_ms + seg.annotation.pause_after_ms
    return DubbingSrtDocument(
        script_id=detail.script.id,
        title=detail.script.title,
        revision=detail.script.revision,
        total_duration_ms=cursor_ms,
        srt_text="\n".join(blocks),
        cues=tuple(cues),
    )


@dataclass(frozen=True, slots=True)
class MeetingBookmarkRecord:
    id: str
    meeting_id: str
    project_id: str
    kind: BookmarkKind
    timestamp_ms: int
    utterance_id: str | None
    speaker_label: str | None
    assignee_label: str | None
    note: str
    checked: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class SpeakerShare:
    speaker: str
    duration_ms: int
    share_ratio: float
    turn_count: int


@dataclass(frozen=True, slots=True)
class TopicChapter:
    index: int
    title: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class DecisionItem:
    id: str
    summary: str
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class ActionItem:
    id: str
    bookmark_id: str | None
    text: str
    assignee_label: str | None
    checked: bool
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class RiskItem:
    id: str
    summary: str
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class VerbatimQuote:
    id: str
    speaker: str
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class StructuredMinutesDocument:
    meeting_id: str
    transcript_id: str
    source_revision: int
    llm_summary_status: LlmSummaryStatus
    minutes_text: str | None
    speaker_shares: tuple[SpeakerShare, ...]
    chapters: tuple[TopicChapter, ...]
    decisions: tuple[DecisionItem, ...]
    action_items: tuple[ActionItem, ...]
    risks: tuple[RiskItem, ...]
    verbatim_quotes: tuple[VerbatimQuote, ...]


def extract_structured_minutes(
    *,
    meeting_id: str,
    transcript_id: str,
    source_revision: int,
    transcript_text: str,
    bookmarks: tuple[MeetingBookmarkRecord, ...],
    llm_summary_status: LlmSummaryStatus,
    minutes_text: str | None,
) -> StructuredMinutesDocument:
    """Deterministically extract speaker shares, chapters, items, and quotes.

    Works 100% locally even when intranet LLM is disabled (`llm_summary_status == 'disabled'`).
    """
    utterances: list[tuple[str, int, int, str]] = []
    cursor_ms = 0
    for raw_line in transcript_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _TIMED_SPEAKER_LINE.match(line)
        if match is not None:
            speaker = match.group("speaker").strip()
            body = match.group("text").strip()
            if match.group("mm") is not None and match.group("ss") is not None:
                start_ms = (int(match.group("mm")) * 60 + int(match.group("ss"))) * 1000
            else:
                start_ms = cursor_ms
        else:
            speaker = "发言人"
            body = line
            start_ms = cursor_ms
        dur_ms = estimate_segment_speech_ms(body, speaking_rate=1.0)
        end_ms = start_ms + dur_ms
        utterances.append((speaker, start_ms, end_ms, body))
        cursor_ms = max(cursor_ms, end_ms + 300)

    # 1. Speaker shares
    speaker_totals: dict[str, list[int]] = {}
    for speaker, start_ms, end_ms, _ in utterances:
        slot = speaker_totals.setdefault(speaker, [0, 0])
        slot[0] += max(1, end_ms - start_ms)
        slot[1] += 1
    total_speech_ms = sum(pair[0] for pair in speaker_totals.values())
    speaker_shares = tuple(
        SpeakerShare(
            speaker=spk,
            duration_ms=dur,
            share_ratio=round(dur / total_speech_ms, 4) if total_speech_ms > 0 else 0.0,
            turn_count=turns,
        )
        for spk, (dur, turns) in sorted(speaker_totals.items(), key=lambda kv: (-kv[1][0], kv[0]))
    )

    # 2. Chapters (group utterances into up to 4 contiguous topic windows)
    chapters: list[TopicChapter] = []
    if utterances:
        chunk_size = max(1, math.ceil(len(utterances) / min(4, len(utterances))))
        for idx, offset in enumerate(range(0, len(utterances), chunk_size), start=1):
            group = utterances[offset : offset + chunk_size]
            first_text = group[0][3]
            title = first_text[:36] + ("…" if len(first_text) > 36 else "")
            chapters.append(
                TopicChapter(
                    index=idx,
                    title=title,
                    start_ms=group[0][1],
                    end_ms=group[-1][2],
                )
            )

    # 3. Decisions, action items, risks from persisted bookmarks + deterministic line cues
    decisions: list[DecisionItem] = []
    action_items: list[ActionItem] = []
    risks: list[RiskItem] = []
    quotes: list[VerbatimQuote] = []

    ordered_bookmarks = sorted(bookmarks, key=lambda b: (b.timestamp_ms, b.id))
    for bmk in ordered_bookmarks:
        if bmk.kind == "decision":
            decisions.append(
                DecisionItem(id=f"dec-{bmk.id}", summary=bmk.note, timestamp_ms=bmk.timestamp_ms)
            )
        elif bmk.kind == "action_item":
            action_items.append(
                ActionItem(
                    id=f"act-{bmk.id}",
                    bookmark_id=bmk.id,
                    text=bmk.note,
                    assignee_label=bmk.assignee_label,
                    checked=bmk.checked,
                    timestamp_ms=bmk.timestamp_ms,
                )
            )
        elif bmk.kind == "risk":
            risks.append(
                RiskItem(id=f"risk-{bmk.id}", summary=bmk.note, timestamp_ms=bmk.timestamp_ms)
            )
        else:
            quotes.append(
                VerbatimQuote(
                    id=f"quote-{bmk.id}",
                    speaker=bmk.speaker_label or "重点标记",
                    text=bmk.note,
                    start_ms=bmk.timestamp_ms,
                    end_ms=bmk.timestamp_ms + 3000,
                )
            )

    for idx, (speaker, start_ms, end_ms, body) in enumerate(utterances, start=1):
        if any(token in body for token in ("决定", "决议", "确定", "拍板")) and len(decisions) < 8:
            decisions.append(
                DecisionItem(id=f"dec-utt-{idx}", summary=body[:200], timestamp_ms=start_ms)
            )
        if (
            any(token in body for token in ("待办", "跟进", "负责", "TODO"))
            and len(action_items) < 12
        ):
            action_items.append(
                ActionItem(
                    id=f"act-utt-{idx}",
                    bookmark_id=None,
                    text=body[:200],
                    assignee_label=speaker if speaker != "发言人" else None,
                    checked=False,
                    timestamp_ms=start_ms,
                )
            )
        if any(token in body for token in ("风险", "阻塞", "延期", "告警")) and len(risks) < 8:
            risks.append(RiskItem(id=f"risk-utt-{idx}", summary=body[:200], timestamp_ms=start_ms))
        if len(quotes) < 5:
            quotes.append(
                VerbatimQuote(
                    id=f"quote-utt-{idx}",
                    speaker=speaker,
                    text=body[:240],
                    start_ms=start_ms,
                    end_ms=end_ms,
                )
            )

    return StructuredMinutesDocument(
        meeting_id=meeting_id,
        transcript_id=transcript_id,
        source_revision=source_revision,
        llm_summary_status=llm_summary_status,
        minutes_text=minutes_text,
        speaker_shares=speaker_shares,
        chapters=tuple(chapters),
        decisions=tuple(decisions),
        action_items=tuple(action_items),
        risks=tuple(risks),
        verbatim_quotes=tuple(quotes),
    )


@dataclass(frozen=True, slots=True)
class AssistantCitationRecord:
    source_kind: Literal["transcript", "meeting", "lexicon"]
    resource_id: str
    title: str
    snippet: str
    timestamp_ms: int | None


@dataclass(frozen=True, slots=True)
class GroundedAssistantTurnRecord:
    turn: AssistantTurn
    knowledge_scopes: tuple[KnowledgeScope, ...]
    citations: tuple[AssistantCitationRecord, ...]


def split_text_for_dubbing_handoff(text: str | None) -> tuple[str, ...]:
    """Split a completed assistant reply into bounded dubbing segment cards."""
    if text is None or not text.strip():
        raise InvalidVersionChangeError("assistant turn has no output text for dubbing handoff")
    raw_parts = [chunk.strip() for chunk in _SENTENCE_SPLIT.split(text.strip()) if chunk.strip()]
    if not raw_parts:
        raise InvalidVersionChangeError("assistant turn output text is blank")
    return tuple(raw_parts[:64])


@dataclass(frozen=True, slots=True)
class OverviewCounts:
    active_projects: int
    transcripts: int
    dubbing_scripts: int
    sealed_meetings: int


@dataclass(frozen=True, slots=True)
class OverviewRecentItem:
    id: str
    kind: Literal["transcript", "dubbing_script", "meeting"]
    project_id: str
    project_name: str
    title: str
    status: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class OverviewDailyTrendBucket:
    date: str
    transcripts_count: int
    dubbing_segments_count: int
    meetings_count: int


@dataclass(frozen=True, slots=True)
class OverviewSnapshot:
    workspace_id: str
    generated_at: datetime
    counts: OverviewCounts
    recent_items: tuple[OverviewRecentItem, ...]
    weekly_trend: tuple[OverviewDailyTrendBucket, ...]
