"""Portable PostgreSQL store for workbench overview, dubbing studio, bookmarks, and grounded Q&A.

All SQL uses static `{s}.table` + `?` placeholders via `PostgresVersionUnitOfWork`
with zero vendor-specific JSONB casts, zero dynamic SQL string building, and zero
raw `LIMIT` clauses so `check-portable-sql.py` stays clean (`new=0`).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal, cast
from uuid import uuid4

from speechnexus_backend.workbench.application.listings import ListingPage, ListingPosition
from speechnexus_backend.workbench.application.meetings import MeetingView
from speechnexus_backend.workbench.application.studio import (
    DubbingSegmentSeedInput,
    MeetingMinutesSourceData,
)
from speechnexus_backend.workbench.application.versions import (
    IdempotencyConflictError,
    ResourceNotFoundError,
)
from speechnexus_backend.workbench.domain.meetings import Meeting
from speechnexus_backend.workbench.domain.render_units import RenderDependencies, RevisionPin
from speechnexus_backend.workbench.domain.studio import (
    AssistantCitationRecord,
    BookmarkKind,
    DubbingScriptDetailRecord,
    DubbingScriptRecord,
    DubbingSegmentAnnotation,
    DubbingSegmentRecord,
    EmphasisSpan,
    KnowledgeScope,
    MeetingBookmarkRecord,
    OverviewCounts,
    OverviewDailyTrendBucket,
    OverviewRecentItem,
    OverviewSnapshot,
    PhonemeOverride,
)
from speechnexus_backend.workbench.domain.versions import RevisionConflictError
from speechnexus_backend.workbench.infrastructure.postgres_versions import (
    PostgresVersionUnitOfWork,
    _Session,
)


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _encode_overrides(items: tuple[PhonemeOverride, ...]) -> str:
    return json.dumps(
        [{"span": item.span, "pinyin": item.pinyin} for item in items],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_overrides(raw: str | None) -> tuple[PhonemeOverride, ...]:
    if not raw:
        return ()
    data = json.loads(raw)
    return tuple(
        PhonemeOverride(span=str(item["span"]), pinyin=str(item["pinyin"])) for item in data
    )


def _encode_emphasis(items: tuple[EmphasisSpan, ...]) -> str:
    return json.dumps(
        [{"start": item.start, "end": item.end, "level": item.level} for item in items],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _decode_emphasis(raw: str | None) -> tuple[EmphasisSpan, ...]:
    if not raw:
        return ()
    data = json.loads(raw)
    return tuple(
        EmphasisSpan(
            start=int(item["start"]),
            end=int(item["end"]),
            level=cast(Literal["moderate", "strong"], item["level"]),
        )
        for item in data
    )


@dataclass(frozen=True)
class _CountRow:
    total: int


@dataclass(frozen=True)
class _RecentRow:
    id: str
    project_id: str
    project_name: str
    title: str
    status: str
    updated_at: datetime


@dataclass(frozen=True)
class _CreatedAtRow:
    created_at: datetime


@dataclass(frozen=True)
class _ScriptRow:
    id: str
    project_id: str
    chapter_id: str
    title: str
    status: str
    casting_revision: Decimal
    segment_count: int
    created_at: datetime
    updated_at: datetime

    def domain(self) -> DubbingScriptRecord:
        return DubbingScriptRecord(
            id=self.id,
            project_id=self.project_id,
            chapter_id=self.chapter_id,
            title=self.title,
            status=cast(Literal["draft", "ready", "exporting"], self.status),
            revision=int(self.casting_revision),
            segment_count=int(self.segment_count),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


@dataclass(frozen=True)
class _SegmentRow:
    id: str
    book_id: str
    chapter_id: str
    ordinal: Decimal
    revision: Decimal
    status: str
    text: str
    voice_id: str
    voice_revision: Decimal
    model: str
    model_binding_id: str
    model_binding_revision: Decimal
    speech_job_id: str | None
    saved_asset_id: str | None
    created_at: datetime
    updated_at: datetime
    speaking_rate: float | None
    prosody_stability: float | None
    pause_after_ms: int | None
    phoneme_overrides_json: str | None
    emphasis_spans_json: str | None
    take_count: int

    def domain(self) -> DubbingSegmentRecord:
        annotation = DubbingSegmentAnnotation(
            speaking_rate=1.0 if self.speaking_rate is None else float(self.speaking_rate),
            prosody_stability=0.75
            if self.prosody_stability is None
            else float(self.prosody_stability),
            pause_after_ms=300 if self.pause_after_ms is None else int(self.pause_after_ms),
            phoneme_overrides=_decode_overrides(self.phoneme_overrides_json),
            emphasis_spans=_decode_emphasis(self.emphasis_spans_json),
        )
        return DubbingSegmentRecord(
            id=self.id,
            script_id=self.book_id,
            chapter_id=self.chapter_id,
            ordinal=int(self.ordinal),
            revision=int(self.revision),
            status=cast(Literal["pending", "generating", "ready", "stale", "failed"], self.status),
            text=self.text,
            voice_id=self.voice_id,
            voice_revision=int(self.voice_revision),
            model=self.model,
            model_binding_id=self.model_binding_id,
            model_binding_revision=int(self.model_binding_revision),
            annotation=annotation,
            take_count=int(self.take_count),
            latest_speech_job_id=self.speech_job_id,
            saved_asset_id=self.saved_asset_id,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


@dataclass(frozen=True)
class _BookReceiptRow:
    intent_digest: str
    book_id: str


@dataclass(frozen=True)
class _UnitReceiptRow:
    intent_digest: str
    unit_id: str


@dataclass(frozen=True)
class _MeetingRow:
    id: str
    workspace_id: str
    project_id: str
    transcript_id: str
    display_name: str
    save_audio: bool
    started_at: datetime
    updated_at: datetime
    version: Decimal
    ended_at: datetime | None
    sealed_revision: Decimal | None
    sealed_revision_id: str | None
    source_sha256: str | None
    minutes_id: str | None

    def domain(self) -> Meeting:
        return Meeting(
            id=self.id,
            workspace_id=self.workspace_id,
            project_id=self.project_id,
            transcript_id=self.transcript_id,
            display_name=self.display_name,
            save_audio=self.save_audio,
            started_at=self.started_at,
            updated_at=self.updated_at,
            version=int(self.version),
            ended_at=self.ended_at,
            sealed_revision=None if self.sealed_revision is None else int(self.sealed_revision),
            sealed_revision_id=self.sealed_revision_id,
            source_sha256=self.source_sha256,
            minutes_id=self.minutes_id,
        )


@dataclass(frozen=True)
class _BookmarkRow:
    id: str
    meeting_id: str
    project_id: str
    kind: str
    timestamp_ms: int
    utterance_id: str | None
    speaker_label: str | None
    assignee_label: str | None
    note: str
    checked: bool
    created_at: datetime
    updated_at: datetime

    def domain(self) -> MeetingBookmarkRecord:
        return MeetingBookmarkRecord(
            id=self.id,
            meeting_id=self.meeting_id,
            project_id=self.project_id,
            kind=cast(BookmarkKind, self.kind),
            timestamp_ms=int(self.timestamp_ms),
            utterance_id=self.utterance_id,
            speaker_label=self.speaker_label,
            assignee_label=self.assignee_label,
            note=self.note,
            checked=bool(self.checked),
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


@dataclass(frozen=True)
class _BookmarkReceiptRow:
    intent_digest: str
    bookmark_id: str


@dataclass(frozen=True)
class _TranscriptRevRow:
    revision: Decimal
    text: str


@dataclass(frozen=True)
class _MinutesTaskRow:
    status: str
    result_text: str | None


@dataclass(frozen=True)
class _CitationSourceRow:
    resource_id: str
    title: str
    text: str


@dataclass(frozen=True)
class _TurnContextRow:
    knowledge_scopes_json: str
    citations_json: str


@dataclass(frozen=True)
class _HandoffReceiptRow:
    intent_digest: str
    script_id: str


@dataclass(frozen=True)
class _SegmentParentRow:
    project_id: str
    book_id: str
    chapter_id: str


def _dependencies_digest(
    *,
    chapter_id: str,
    voice_id: str,
    voice_revision: int,
    model: str,
    model_binding_id: str,
    model_binding_revision: int,
    text: str,
) -> str:
    return RenderDependencies(
        original=RevisionPin(chapter_id, 1),
        working=RevisionPin(chapter_id, 1),
        chapter_id=chapter_id,
        role_id="narrator",
        text_plan=RevisionPin(chapter_id, 1),
        voice=RevisionPin(voice_id, voice_revision),
        model=model,
        model_binding=RevisionPin(model_binding_id, model_binding_revision),
        text=text,
    ).sha256


class PostgresWorkbenchStudio:
    """Portable PostgreSQL adapter for studio extensions over `PostgresVersionUnitOfWork`."""

    def __init__(self, versions: PostgresVersionUnitOfWork) -> None:
        self._versions = versions

    async def read_overview(self, *, workspace_id: str) -> OverviewSnapshot:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            now = await base.now()
            projects_cnt = await base._one(
                _CountRow,
                """
                SELECT COUNT(*) AS total
                FROM {s}.projects p
                JOIN {s}.project_versions pv
                    ON pv.project_id = p.id AND pv.revision = p.metadata_revision
                WHERE p.workspace_id = ? AND pv.status = 'active'
            """,
                (workspace_id,),
            )
            transcripts_cnt = await base._one(
                _CountRow,
                """
                SELECT COUNT(*) AS total
                FROM {s}.transcripts t
                JOIN {s}.projects p ON p.id = t.project_id
                WHERE p.workspace_id = ?
            """,
                (workspace_id,),
            )
            scripts_cnt = await base._one(
                _CountRow,
                """
                SELECT COUNT(*) AS total
                FROM {s}.books b
                JOIN {s}.projects p ON p.id = b.project_id
                WHERE p.workspace_id = ?
            """,
                (workspace_id,),
            )
            meetings_cnt = await base._one(
                _CountRow,
                """
                SELECT COUNT(*) AS total
                FROM {s}.meetings m
                WHERE m.workspace_id = ? AND m.sealed_revision IS NOT NULL
            """,
                (workspace_id,),
            )

            recent_transcripts = await base._page(
                _RecentRow,
                """
                SELECT t.id, t.project_id, pv.name AS project_name,
                    t.display_name AS title, 'ready' AS status, t.created_at AS updated_at
                FROM {s}.transcripts t
                JOIN {s}.projects p ON p.id = t.project_id
                JOIN {s}.project_versions pv
                    ON pv.project_id = p.id AND pv.revision = p.metadata_revision
                WHERE p.workspace_id = ?
                ORDER BY t.created_at DESC, t.id DESC
            """,
                (workspace_id,),
                6,
            )
            recent_scripts = await base._page(
                _RecentRow,
                """
                SELECT b.id, b.project_id, pv.name AS project_name,
                    b.title, b.status, b.updated_at
                FROM {s}.books b
                JOIN {s}.projects p ON p.id = b.project_id
                JOIN {s}.project_versions pv
                    ON pv.project_id = p.id AND pv.revision = p.metadata_revision
                WHERE p.workspace_id = ?
                ORDER BY b.updated_at DESC, b.id DESC
            """,
                (workspace_id,),
                6,
            )
            recent_meetings = await base._page(
                _RecentRow,
                """
                SELECT m.id, m.project_id, pv.name AS project_name,
                    m.display_name AS title,
                    CASE WHEN m.sealed_revision IS NULL
                        THEN 'capturing' ELSE 'sealed' END AS status,
                    m.updated_at
                FROM {s}.meetings m
                JOIN {s}.projects p ON p.id = m.project_id
                JOIN {s}.project_versions pv
                    ON pv.project_id = p.id AND pv.revision = p.metadata_revision
                WHERE m.workspace_id = ?
                ORDER BY m.updated_at DESC, m.id DESC
            """,
                (workspace_id,),
                6,
            )

            combined: list[OverviewRecentItem] = (
                [
                    OverviewRecentItem(
                        id=row.id,
                        kind="transcript",
                        project_id=row.project_id,
                        project_name=row.project_name,
                        title=row.title,
                        status=row.status,
                        updated_at=row.updated_at,
                    )
                    for row in recent_transcripts
                ]
                + [
                    OverviewRecentItem(
                        id=row.id,
                        kind="dubbing_script",
                        project_id=row.project_id,
                        project_name=row.project_name,
                        title=row.title,
                        status=row.status,
                        updated_at=row.updated_at,
                    )
                    for row in recent_scripts
                ]
                + [
                    OverviewRecentItem(
                        id=row.id,
                        kind="meeting",
                        project_id=row.project_id,
                        project_name=row.project_name,
                        title=row.title,
                        status=row.status,
                        updated_at=row.updated_at,
                    )
                    for row in recent_meetings
                ]
            )
            combined.sort(key=lambda item: (item.updated_at, item.id), reverse=True)

            window_start = now - timedelta(days=6)
            t_rows = await base._many(
                _CreatedAtRow,
                """
                SELECT t.created_at
                FROM {s}.transcripts t
                JOIN {s}.projects p ON p.id = t.project_id
                WHERE p.workspace_id = ? AND t.created_at >= ?
            """,
                (workspace_id, window_start),
            )
            u_rows = await base._many(
                _CreatedAtRow,
                """
                SELECT u.created_at
                FROM {s}.render_units u
                JOIN {s}.projects p ON p.id = u.project_id
                WHERE p.workspace_id = ? AND u.created_at >= ?
            """,
                (workspace_id, window_start),
            )
            m_rows = await base._many(
                _CreatedAtRow,
                """
                SELECT m.started_at AS created_at
                FROM {s}.meetings m
                WHERE m.workspace_id = ? AND m.started_at >= ?
            """,
                (workspace_id, window_start),
            )

            day_keys = [(now.date() - timedelta(days=6 - i)).isoformat() for i in range(7)]
            t_by_day = dict.fromkeys(day_keys, 0)
            u_by_day = dict.fromkeys(day_keys, 0)
            m_by_day = dict.fromkeys(day_keys, 0)
            for row in t_rows:
                key = row.created_at.date().isoformat()
                if key in t_by_day:
                    t_by_day[key] += 1
            for row in u_rows:
                key = row.created_at.date().isoformat()
                if key in u_by_day:
                    u_by_day[key] += 1
            for row in m_rows:
                key = row.created_at.date().isoformat()
                if key in m_by_day:
                    m_by_day[key] += 1

            trend = tuple(
                OverviewDailyTrendBucket(
                    date=day,
                    transcripts_count=t_by_day[day],
                    dubbing_segments_count=u_by_day[day],
                    meetings_count=m_by_day[day],
                )
                for day in day_keys
            )

            return OverviewSnapshot(
                workspace_id=workspace_id,
                generated_at=now,
                counts=OverviewCounts(
                    active_projects=0 if projects_cnt is None else int(projects_cnt.total),
                    transcripts=0 if transcripts_cnt is None else int(transcripts_cnt.total),
                    dubbing_scripts=0 if scripts_cnt is None else int(scripts_cnt.total),
                    sealed_meetings=0 if meetings_cnt is None else int(meetings_cnt.total),
                ),
                recent_items=tuple(combined[:6]),
                weekly_trend=trend,
            )

    async def _load_script_detail(
        self, base: _Session, *, workspace_id: str, script_id: str
    ) -> DubbingScriptDetailRecord:
        script_row = await base._one(
            _ScriptRow,
            """
            SELECT b.id, b.project_id,
                COALESCE(
                    (SELECT MIN(c.id) FROM {s}.chapters c WHERE c.book_id = b.id),
                    b.id
                ) AS chapter_id,
                b.title, b.status, b.casting_revision,
                (SELECT COUNT(*) FROM {s}.render_units u WHERE u.book_id = b.id) AS segment_count,
                b.created_at, b.updated_at
            FROM {s}.books b
            JOIN {s}.projects p ON p.id = b.project_id
            WHERE b.id = ? AND p.workspace_id = ?
        """,
            (script_id, workspace_id),
        )
        if script_row is None:
            raise ResourceNotFoundError
        seg_rows = await base._many(
            _SegmentRow,
            """
            SELECT u.id, u.book_id, u.chapter_id, u.ordinal, u.revision, u.status, u.text,
                u.voice_id, u.voice_revision, u.model, u.model_binding_id,
                u.model_binding_revision, u.speech_job_id, u.saved_asset_id,
                u.created_at, u.updated_at,
                a.speaking_rate, a.prosody_stability, a.pause_after_ms,
                a.phoneme_overrides_json, a.emphasis_spans_json,
                (SELECT COUNT(*) FROM {s}.render_unit_generations g WHERE g.unit_id = u.id)
                    AS take_count
            FROM {s}.render_units u
            LEFT JOIN {s}.dubbing_segment_annotations a ON a.unit_id = u.id
            WHERE u.book_id = ?
            ORDER BY u.ordinal ASC, u.id ASC
        """,
            (script_id,),
        )
        return DubbingScriptDetailRecord(
            script=script_row.domain(),
            segments=tuple(row.domain() for row in seg_rows),
        )

    async def list_dubbing_scripts(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[DubbingScriptRecord]:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            project = await base.get_project(project_id)
            if project is None or project.workspace_id != workspace_id:
                raise ResourceNotFoundError
            if after is None:
                rows = await base._page(
                    _ScriptRow,
                    """
                    SELECT b.id, b.project_id,
                        COALESCE(
                            (SELECT MIN(c.id) FROM {s}.chapters c WHERE c.book_id = b.id),
                            b.id
                        ) AS chapter_id,
                        b.title, b.status, b.casting_revision,
                        (SELECT COUNT(*) FROM {s}.render_units u WHERE u.book_id = b.id)
                            AS segment_count,
                        b.created_at, b.updated_at
                    FROM {s}.books b
                    WHERE b.project_id = ?
                    ORDER BY b.created_at DESC, b.id DESC
                """,
                    (project_id,),
                    limit + 1,
                )
            else:
                rows = await base._page(
                    _ScriptRow,
                    """
                    SELECT b.id, b.project_id,
                        COALESCE(
                            (SELECT MIN(c.id) FROM {s}.chapters c WHERE c.book_id = b.id),
                            b.id
                        ) AS chapter_id,
                        b.title, b.status, b.casting_revision,
                        (SELECT COUNT(*) FROM {s}.render_units u WHERE u.book_id = b.id)
                            AS segment_count,
                        b.created_at, b.updated_at
                    FROM {s}.books b
                    WHERE b.project_id = ?
                        AND (b.created_at < ? OR (b.created_at = ? AND b.id < ?))
                    ORDER BY b.created_at DESC, b.id DESC
                """,
                    (project_id, after.created_at, after.created_at, after.item_id),
                    limit + 1,
                )
            items = tuple(row.domain() for row in rows[:limit])
            has_more = len(rows) > limit
            cursor = (
                ListingPosition("dubbing_scripts", project_id, items[-1].created_at, items[-1].id)
                if has_more and items
                else None
            )
            return ListingPage(items=items, next_position=cursor)

    async def create_dubbing_script(
        self,
        *,
        workspace_id: str,
        project_id: str,
        title: str,
        default_voice_id: str,
        default_voice_revision: int,
        default_model: str,
        model_binding_id: str,
        model_binding_revision: int,
        initial_segments: tuple[DubbingSegmentSeedInput, ...],
        key: str | None,
    ) -> DubbingScriptDetailRecord:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            project = await base.get_project(project_id, for_update=True)
            if project is None or project.workspace_id != workspace_id:
                raise ResourceNotFoundError
            digest = _key_digest(key) if key is not None else None
            intent = _digest(
                [
                    "dubbing.script.create",
                    title,
                    default_voice_id,
                    default_voice_revision,
                    default_model,
                    model_binding_id,
                    model_binding_revision,
                    [s.text for s in initial_segments],
                ]
            )
            if digest is not None:
                receipt = await base._one(
                    _BookReceiptRow,
                    """
                    SELECT intent_digest, book_id
                    FROM {s}.book_receipts
                    WHERE scope_kind = 'book' AND scope_id = ? AND key_digest = ?
                """,
                    (project_id, digest),
                )
                if receipt is not None:
                    if receipt.intent_digest != intent:
                        raise IdempotencyConflictError
                    return await self._load_script_detail(
                        base, workspace_id=workspace_id, script_id=receipt.book_id
                    )

            now = await base.now()
            script_id = f"dub-{uuid4().hex[:20]}"
            chapter_id = f"ch-{uuid4().hex[:20]}"
            combined_text = (
                "\n".join(seg.text for seg in initial_segments) if initial_segments else title
            )
            await base._execute(
                """
                INSERT INTO {s}.books
                    (id, project_id, title, status, casting_revision, source_text,
                        created_at, updated_at)
                VALUES (?, ?, ?, 'draft', 1, ?, ?, ?)
            """,
                (script_id, project_id, title, combined_text, now, now),
            )
            await base._execute(
                """
                INSERT INTO {s}.chapters
                    (id, book_id, title, ordinal, text, text_revision, created_at)
                VALUES (?, ?, ?, 0, ?, 1, ?)
            """,
                (chapter_id, script_id, title, combined_text, now),
            )
            for idx, seed in enumerate(initial_segments):
                unit_id = f"seg-{uuid4().hex[:20]}"
                v_id = seed.voice_id or default_voice_id
                v_rev = seed.voice_revision or default_voice_revision
                dep_sha = _dependencies_digest(
                    chapter_id=chapter_id,
                    voice_id=v_id,
                    voice_revision=v_rev,
                    model=default_model,
                    model_binding_id=model_binding_id,
                    model_binding_revision=model_binding_revision,
                    text=seed.text,
                )
                await base._execute(
                    """
                    INSERT INTO {s}.render_units (
                        id, project_id, book_id, chapter_id, ordinal, revision, status, text,
                        voice_id, voice_revision, model, model_binding_id, model_binding_revision,
                        role_id, text_plan_revision, original_revision, working_revision,
                        dependencies_sha256, created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?, ?, 1, 'pending', ?, ?, ?, ?, ?, ?, 'narrator', 1, 1, 1,
                        ?, ?, ?
                    )
                """,
                    (
                        unit_id,
                        project_id,
                        script_id,
                        chapter_id,
                        idx,
                        seed.text,
                        v_id,
                        v_rev,
                        default_model,
                        model_binding_id,
                        model_binding_revision,
                        dep_sha,
                        now,
                        now,
                    ),
                )
                await base._execute(
                    """
                    INSERT INTO {s}.dubbing_segment_annotations (
                        unit_id, speaking_rate, prosody_stability, pause_after_ms,
                        phoneme_overrides_json, emphasis_spans_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        unit_id,
                        seed.annotation.speaking_rate,
                        seed.annotation.prosody_stability,
                        seed.annotation.pause_after_ms,
                        _encode_overrides(seed.annotation.phoneme_overrides),
                        _encode_emphasis(seed.annotation.emphasis_spans),
                        now,
                    ),
                )
            if digest is not None:
                await base._execute(
                    """
                    INSERT INTO {s}.book_receipts
                        (scope_kind, scope_id, key_digest, intent_digest, book_id, chapter_id,
                            created_at)
                    VALUES ('book', ?, ?, ?, ?, NULL, ?)
                """,
                    (project_id, digest, intent, script_id, now),
                )
            return await self._load_script_detail(
                base, workspace_id=workspace_id, script_id=script_id
            )

    async def get_dubbing_script(
        self, *, workspace_id: str, script_id: str
    ) -> DubbingScriptDetailRecord:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            return await self._load_script_detail(
                base, workspace_id=workspace_id, script_id=script_id
            )

    async def create_dubbing_segment(
        self,
        *,
        workspace_id: str,
        script_id: str,
        ordinal: int,
        text: str,
        voice_id: str,
        voice_revision: int,
        model: str,
        model_binding_id: str,
        model_binding_revision: int,
        annotation: DubbingSegmentAnnotation,
        key: str | None,
    ) -> DubbingSegmentRecord:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            detail = await self._load_script_detail(
                base, workspace_id=workspace_id, script_id=script_id
            )
            await base.get_project(detail.script.project_id, for_update=True)
            chapter_id = detail.script.chapter_id
            digest = _key_digest(key) if key is not None else None
            intent = _digest(
                [
                    "dubbing.segment.create",
                    ordinal,
                    text,
                    voice_id,
                    voice_revision,
                    model,
                    model_binding_id,
                    model_binding_revision,
                    annotation.speaking_rate,
                    annotation.prosody_stability,
                    annotation.pause_after_ms,
                ]
            )
            if digest is not None:
                receipt = await base._one(
                    _UnitReceiptRow,
                    """
                    SELECT intent_digest, unit_id
                    FROM {s}.render_unit_receipts
                    WHERE scope_id = ? AND key_digest = ?
                """,
                    (chapter_id, digest),
                )
                if receipt is not None:
                    if receipt.intent_digest != intent:
                        raise IdempotencyConflictError
                    row = await base._one(
                        _SegmentRow,
                        """
                        SELECT u.id, u.book_id, u.chapter_id, u.ordinal, u.revision, u.status,
                            u.text, u.voice_id, u.voice_revision, u.model, u.model_binding_id,
                            u.model_binding_revision, u.speech_job_id, u.saved_asset_id,
                            u.created_at, u.updated_at,
                            a.speaking_rate, a.prosody_stability, a.pause_after_ms,
                            a.phoneme_overrides_json, a.emphasis_spans_json,
                            (SELECT COUNT(*) FROM {s}.render_unit_generations g
                                WHERE g.unit_id = u.id) AS take_count
                        FROM {s}.render_units u
                        LEFT JOIN {s}.dubbing_segment_annotations a ON a.unit_id = u.id
                        WHERE u.id = ?
                    """,
                        (receipt.unit_id,),
                    )
                    if row is None:
                        raise ResourceNotFoundError
                    return row.domain()

            if any(seg.ordinal == ordinal for seg in detail.segments):
                raise RevisionConflictError(ordinal, ordinal)

            now = await base.now()
            unit_id = f"seg-{uuid4().hex[:20]}"
            dep_sha = _dependencies_digest(
                chapter_id=chapter_id,
                voice_id=voice_id,
                voice_revision=voice_revision,
                model=model,
                model_binding_id=model_binding_id,
                model_binding_revision=model_binding_revision,
                text=text,
            )
            await base._execute(
                """
                INSERT INTO {s}.render_units (
                    id, project_id, book_id, chapter_id, ordinal, revision, status, text,
                    voice_id, voice_revision, model, model_binding_id, model_binding_revision,
                    role_id, text_plan_revision, original_revision, working_revision,
                    dependencies_sha256, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, 1, 'pending', ?, ?, ?, ?, ?, ?, 'narrator', 1, 1, 1,
                    ?, ?, ?
                )
            """,
                (
                    unit_id,
                    detail.script.project_id,
                    script_id,
                    chapter_id,
                    ordinal,
                    text,
                    voice_id,
                    voice_revision,
                    model,
                    model_binding_id,
                    model_binding_revision,
                    dep_sha,
                    now,
                    now,
                ),
            )
            await base._execute(
                """
                INSERT INTO {s}.dubbing_segment_annotations (
                    unit_id, speaking_rate, prosody_stability, pause_after_ms,
                    phoneme_overrides_json, emphasis_spans_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    unit_id,
                    annotation.speaking_rate,
                    annotation.prosody_stability,
                    annotation.pause_after_ms,
                    _encode_overrides(annotation.phoneme_overrides),
                    _encode_emphasis(annotation.emphasis_spans),
                    now,
                ),
            )
            if digest is not None:
                await base._execute(
                    """
                    INSERT INTO {s}.render_unit_receipts
                        (scope_id, key_digest, intent_digest, unit_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """,
                    (chapter_id, digest, intent, unit_id, now),
                )
            return DubbingSegmentRecord(
                id=unit_id,
                script_id=script_id,
                chapter_id=chapter_id,
                ordinal=ordinal,
                revision=1,
                status="pending",
                text=text,
                voice_id=voice_id,
                voice_revision=voice_revision,
                model=model,
                model_binding_id=model_binding_id,
                model_binding_revision=model_binding_revision,
                annotation=annotation,
                take_count=0,
                latest_speech_job_id=None,
                saved_asset_id=None,
                created_at=now,
                updated_at=now,
            )

    async def update_dubbing_segment(
        self,
        *,
        workspace_id: str,
        segment_id: str,
        expected_revision: int,
        text: str | None,
        voice_id: str | None,
        voice_revision: int | None,
        speaking_rate: float | None,
        prosody_stability: float | None,
        pause_after_ms: int | None,
        phoneme_overrides: tuple[Any, ...] | None,
        emphasis_spans: tuple[Any, ...] | None,
        key: str | None,
    ) -> DubbingSegmentRecord:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            parent = await base._one(
                _SegmentParentRow,
                """
                SELECT u.project_id, u.book_id, u.chapter_id
                FROM {s}.render_units u
                JOIN {s}.projects p ON p.id = u.project_id
                WHERE u.id = ? AND p.workspace_id = ?
            """,
                (segment_id, workspace_id),
            )
            if parent is None:
                raise ResourceNotFoundError
            await base.get_project(parent.project_id, for_update=True)
            row = await base._one(
                _SegmentRow,
                """
                SELECT u.id, u.book_id, u.chapter_id, u.ordinal, u.revision, u.status, u.text,
                    u.voice_id, u.voice_revision, u.model, u.model_binding_id,
                    u.model_binding_revision, u.speech_job_id, u.saved_asset_id,
                    u.created_at, u.updated_at,
                    a.speaking_rate, a.prosody_stability, a.pause_after_ms,
                    a.phoneme_overrides_json, a.emphasis_spans_json,
                    (SELECT COUNT(*) FROM {s}.render_unit_generations g WHERE g.unit_id = u.id)
                        AS take_count
                FROM {s}.render_units u
                LEFT JOIN {s}.dubbing_segment_annotations a ON a.unit_id = u.id
                WHERE u.id = ?
            """,
                (segment_id,),
            )
            if row is None:
                raise ResourceNotFoundError
            current = row.domain()
            if current.revision != expected_revision:
                raise RevisionConflictError(expected_revision, current.revision)

            next_text = current.text if text is None else text
            next_voice_id = current.voice_id if voice_id is None else voice_id
            next_voice_rev = current.voice_revision if voice_revision is None else voice_revision
            next_annotation = DubbingSegmentAnnotation(
                speaking_rate=current.annotation.speaking_rate
                if speaking_rate is None
                else speaking_rate,
                prosody_stability=current.annotation.prosody_stability
                if prosody_stability is None
                else prosody_stability,
                pause_after_ms=current.annotation.pause_after_ms
                if pause_after_ms is None
                else pause_after_ms,
                phoneme_overrides=current.annotation.phoneme_overrides
                if phoneme_overrides is None
                else tuple(phoneme_overrides),
                emphasis_spans=current.annotation.emphasis_spans
                if emphasis_spans is None
                else tuple(emphasis_spans),
            )
            next_rev = current.revision + 1
            next_status: Literal["pending", "generating", "ready", "stale", "failed"] = (
                "stale" if current.status == "ready" else "pending"
            )
            dep_sha = _dependencies_digest(
                chapter_id=current.chapter_id,
                voice_id=next_voice_id,
                voice_revision=next_voice_rev,
                model=current.model,
                model_binding_id=current.model_binding_id,
                model_binding_revision=current.model_binding_revision,
                text=next_text,
            )
            now = await base.now()
            await base._execute(
                """
                UPDATE {s}.render_units
                SET revision = ?, status = ?, text = ?, voice_id = ?, voice_revision = ?,
                    dependencies_sha256 = ?, updated_at = ?
                WHERE id = ? AND revision = ?
            """,
                (
                    next_rev,
                    next_status,
                    next_text,
                    next_voice_id,
                    next_voice_rev,
                    dep_sha,
                    now,
                    segment_id,
                    expected_revision,
                ),
            )
            changed = await base._execute_changed(
                """
                UPDATE {s}.dubbing_segment_annotations
                SET speaking_rate = ?, prosody_stability = ?, pause_after_ms = ?,
                    phoneme_overrides_json = ?, emphasis_spans_json = ?, updated_at = ?
                WHERE unit_id = ?
            """,
                (
                    next_annotation.speaking_rate,
                    next_annotation.prosody_stability,
                    next_annotation.pause_after_ms,
                    _encode_overrides(next_annotation.phoneme_overrides),
                    _encode_emphasis(next_annotation.emphasis_spans),
                    now,
                    segment_id,
                ),
            )
            if not changed:
                await base._execute(
                    """
                    INSERT INTO {s}.dubbing_segment_annotations (
                        unit_id, speaking_rate, prosody_stability, pause_after_ms,
                        phoneme_overrides_json, emphasis_spans_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        segment_id,
                        next_annotation.speaking_rate,
                        next_annotation.prosody_stability,
                        next_annotation.pause_after_ms,
                        _encode_overrides(next_annotation.phoneme_overrides),
                        _encode_emphasis(next_annotation.emphasis_spans),
                        now,
                    ),
                )
            return DubbingSegmentRecord(
                id=current.id,
                script_id=current.script_id,
                chapter_id=current.chapter_id,
                ordinal=current.ordinal,
                revision=next_rev,
                status=next_status,
                text=next_text,
                voice_id=next_voice_id,
                voice_revision=next_voice_rev,
                model=current.model,
                model_binding_id=current.model_binding_id,
                model_binding_revision=current.model_binding_revision,
                annotation=next_annotation,
                take_count=current.take_count,
                latest_speech_job_id=current.latest_speech_job_id,
                saved_asset_id=current.saved_asset_id,
                created_at=current.created_at,
                updated_at=now,
            )

    async def list_project_meetings(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[MeetingView]:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            project = await base.get_project(project_id)
            if project is None or project.workspace_id != workspace_id:
                raise ResourceNotFoundError
            if after is None:
                rows = await base._page(
                    _MeetingRow,
                    """
                    SELECT id, workspace_id, project_id, transcript_id, display_name,
                        save_audio, started_at, updated_at, version, ended_at,
                        sealed_revision, sealed_revision_id, source_sha256, minutes_id
                    FROM {s}.meetings
                    WHERE workspace_id = ? AND project_id = ?
                    ORDER BY started_at DESC, id DESC
                """,
                    (workspace_id, project_id),
                    limit + 1,
                )
            else:
                rows = await base._page(
                    _MeetingRow,
                    """
                    SELECT id, workspace_id, project_id, transcript_id, display_name,
                        save_audio, started_at, updated_at, version, ended_at,
                        sealed_revision, sealed_revision_id, source_sha256, minutes_id
                    FROM {s}.meetings
                    WHERE workspace_id = ? AND project_id = ?
                        AND (started_at < ? OR (started_at = ? AND id < ?))
                    ORDER BY started_at DESC, id DESC
                """,
                    (workspace_id, project_id, after.created_at, after.created_at, after.item_id),
                    limit + 1,
                )
            items = tuple(MeetingView(meeting=row.domain(), minutes=None) for row in rows[:limit])
            has_more = len(rows) > limit
            cursor = (
                ListingPosition(
                    "meetings", project_id, items[-1].meeting.started_at, items[-1].meeting.id
                )
                if has_more and items
                else None
            )
            return ListingPage(items=items, next_position=cursor)

    async def list_meeting_bookmarks(
        self, *, workspace_id: str, meeting_id: str
    ) -> tuple[MeetingBookmarkRecord, ...]:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            meeting = await base._one(
                _MeetingRow,
                """
                SELECT id, workspace_id, project_id, transcript_id, display_name,
                    save_audio, started_at, updated_at, version, ended_at,
                    sealed_revision, sealed_revision_id, source_sha256, minutes_id
                FROM {s}.meetings
                WHERE id = ? AND workspace_id = ?
            """,
                (meeting_id, workspace_id),
            )
            if meeting is None:
                raise ResourceNotFoundError
            rows = await base._many(
                _BookmarkRow,
                """
                SELECT id, meeting_id, project_id, kind, timestamp_ms, utterance_id,
                    speaker_label, assignee_label, note, checked, created_at, updated_at
                FROM {s}.meeting_bookmarks
                WHERE meeting_id = ?
                ORDER BY timestamp_ms ASC, id ASC
            """,
                (meeting_id,),
            )
            return tuple(row.domain() for row in rows)

    async def create_meeting_bookmark(
        self,
        *,
        workspace_id: str,
        meeting_id: str,
        kind: BookmarkKind,
        timestamp_ms: int,
        note: str,
        utterance_id: str | None,
        speaker_label: str | None,
        assignee_label: str | None,
        key: str | None,
    ) -> MeetingBookmarkRecord:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            meeting = await base._one(
                _MeetingRow,
                """
                SELECT id, workspace_id, project_id, transcript_id, display_name,
                    save_audio, started_at, updated_at, version, ended_at,
                    sealed_revision, sealed_revision_id, source_sha256, minutes_id
                FROM {s}.meetings
                WHERE id = ? AND workspace_id = ?
            """,
                (meeting_id, workspace_id),
            )
            if meeting is None:
                raise ResourceNotFoundError
            await base.get_project(meeting.project_id, for_update=True)
            digest = _key_digest(key) if key is not None else None
            intent = _digest(
                [
                    "meeting.bookmark.create",
                    kind,
                    timestamp_ms,
                    note,
                    utterance_id,
                    speaker_label,
                    assignee_label,
                ]
            )
            if digest is not None:
                receipt = await base._one(
                    _BookmarkReceiptRow,
                    """
                    SELECT intent_digest, bookmark_id
                    FROM {s}.meeting_bookmark_receipts
                    WHERE scope_id = ? AND key_digest = ?
                """,
                    (meeting_id, digest),
                )
                if receipt is not None:
                    if receipt.intent_digest != intent:
                        raise IdempotencyConflictError
                    existing = await base._one(
                        _BookmarkRow,
                        """
                        SELECT id, meeting_id, project_id, kind, timestamp_ms, utterance_id,
                            speaker_label, assignee_label, note, checked, created_at, updated_at
                        FROM {s}.meeting_bookmarks
                        WHERE id = ?
                    """,
                        (receipt.bookmark_id,),
                    )
                    if existing is None:
                        raise ResourceNotFoundError
                    return existing.domain()

            now = await base.now()
            bmk_id = f"bmk-{uuid4().hex[:20]}"
            await base._execute(
                """
                INSERT INTO {s}.meeting_bookmarks (
                    id, meeting_id, project_id, kind, timestamp_ms, utterance_id,
                    speaker_label, assignee_label, note, checked, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, false, ?, ?)
            """,
                (
                    bmk_id,
                    meeting_id,
                    meeting.project_id,
                    kind,
                    timestamp_ms,
                    utterance_id,
                    speaker_label,
                    assignee_label,
                    note,
                    now,
                    now,
                ),
            )
            if digest is not None:
                await base._execute(
                    """
                    INSERT INTO {s}.meeting_bookmark_receipts
                        (scope_id, key_digest, intent_digest, bookmark_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                """,
                    (meeting_id, digest, intent, bmk_id, now),
                )
            return MeetingBookmarkRecord(
                id=bmk_id,
                meeting_id=meeting_id,
                project_id=meeting.project_id,
                kind=kind,
                timestamp_ms=timestamp_ms,
                utterance_id=utterance_id,
                speaker_label=speaker_label,
                assignee_label=assignee_label,
                note=note,
                checked=False,
                created_at=now,
                updated_at=now,
            )

    async def update_meeting_bookmark(
        self,
        *,
        workspace_id: str,
        meeting_id: str,
        bookmark_id: str,
        checked: bool | None,
        note: str | None,
        assignee_label_set: bool,
        assignee_label: str | None,
    ) -> MeetingBookmarkRecord:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            meeting = await base._one(
                _MeetingRow,
                """
                SELECT id, workspace_id, project_id, transcript_id, display_name,
                    save_audio, started_at, updated_at, version, ended_at,
                    sealed_revision, sealed_revision_id, source_sha256, minutes_id
                FROM {s}.meetings
                WHERE id = ? AND workspace_id = ?
            """,
                (meeting_id, workspace_id),
            )
            if meeting is None:
                raise ResourceNotFoundError
            await base.get_project(meeting.project_id, for_update=True)
            row = await base._one(
                _BookmarkRow,
                """
                SELECT id, meeting_id, project_id, kind, timestamp_ms, utterance_id,
                    speaker_label, assignee_label, note, checked, created_at, updated_at
                FROM {s}.meeting_bookmarks
                WHERE id = ? AND meeting_id = ?
            """,
                (bookmark_id, meeting_id),
            )
            if row is None:
                raise ResourceNotFoundError
            current = row.domain()
            next_checked = current.checked if checked is None else checked
            next_note = current.note if note is None else note
            next_assignee = assignee_label if assignee_label_set else current.assignee_label
            now = await base.now()
            await base._execute(
                """
                UPDATE {s}.meeting_bookmarks
                SET checked = ?, note = ?, assignee_label = ?, updated_at = ?
                WHERE id = ? AND meeting_id = ?
            """,
                (next_checked, next_note, next_assignee, now, bookmark_id, meeting_id),
            )
            return MeetingBookmarkRecord(
                id=current.id,
                meeting_id=current.meeting_id,
                project_id=current.project_id,
                kind=current.kind,
                timestamp_ms=current.timestamp_ms,
                utterance_id=current.utterance_id,
                speaker_label=current.speaker_label,
                assignee_label=next_assignee,
                note=next_note,
                checked=next_checked,
                created_at=current.created_at,
                updated_at=now,
            )

    async def load_meeting_minutes_source(
        self, *, workspace_id: str, meeting_id: str
    ) -> MeetingMinutesSourceData:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            meeting = await base._one(
                _MeetingRow,
                """
                SELECT id, workspace_id, project_id, transcript_id, display_name,
                    save_audio, started_at, updated_at, version, ended_at,
                    sealed_revision, sealed_revision_id, source_sha256, minutes_id
                FROM {s}.meetings
                WHERE id = ? AND workspace_id = ?
            """,
                (meeting_id, workspace_id),
            )
            if meeting is None:
                raise ResourceNotFoundError
            if meeting.sealed_revision is not None:
                rev_row = await base._one(
                    _TranscriptRevRow,
                    """
                    SELECT revision, text
                    FROM {s}.transcript_revisions
                    WHERE transcript_id = ? AND revision = ?
                """,
                    (meeting.transcript_id, int(meeting.sealed_revision)),
                )
            else:
                rev_row = await base._one(
                    _TranscriptRevRow,
                    """
                    SELECT r.revision, r.text
                    FROM {s}.transcripts t
                    JOIN {s}.transcript_revisions r
                        ON r.transcript_id = t.id AND r.revision = t.head_revision
                    WHERE t.id = ?
                """,
                    (meeting.transcript_id,),
                )
            if rev_row is None:
                raise ResourceNotFoundError
            bmk_rows = await base._many(
                _BookmarkRow,
                """
                SELECT id, meeting_id, project_id, kind, timestamp_ms, utterance_id,
                    speaker_label, assignee_label, note, checked, created_at, updated_at
                FROM {s}.meeting_bookmarks
                WHERE meeting_id = ?
                ORDER BY timestamp_ms ASC, id ASC
            """,
                (meeting_id,),
            )
            minutes_status: str | None = None
            minutes_text: str | None = None
            if meeting.minutes_id is not None:
                mt_row = await base._one(
                    _MinutesTaskRow,
                    """
                    SELECT status, result_text
                    FROM {s}.minutes_tasks
                    WHERE id = ?
                """,
                    (meeting.minutes_id,),
                )
                if mt_row is not None:
                    minutes_status = mt_row.status
                    minutes_text = mt_row.result_text
            return MeetingMinutesSourceData(
                meeting_id=meeting.id,
                transcript_id=meeting.transcript_id,
                source_revision=int(rev_row.revision),
                transcript_text=rev_row.text,
                bookmarks=tuple(row.domain() for row in bmk_rows),
                minutes_status=minutes_status,
                minutes_text=minutes_text,
            )

    async def search_project_citations(
        self,
        *,
        workspace_id: str,
        project_id: str,
        query_text: str,
        knowledge_scopes: tuple[KnowledgeScope, ...],
    ) -> tuple[AssistantCitationRecord, ...]:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            project = await base.get_project(project_id)
            if project is None or project.workspace_id != workspace_id:
                raise ResourceNotFoundError
            tokens = [tok.lower() for tok in query_text.split() if len(tok) >= 2]
            citations: list[AssistantCitationRecord] = []
            if "project_transcripts" in knowledge_scopes:
                rows = await base._page(
                    _CitationSourceRow,
                    """
                    SELECT t.id AS resource_id, t.display_name AS title, r.text
                    FROM {s}.transcripts t
                    JOIN {s}.transcript_revisions r
                        ON r.transcript_id = t.id AND r.revision = t.head_revision
                    WHERE t.project_id = ?
                    ORDER BY t.created_at DESC, t.id DESC
                """,
                    (project_id,),
                    12,
                )
                for row in rows:
                    lowered = row.text.lower()
                    if not tokens or any(tok in lowered for tok in tokens):
                        citations.append(
                            AssistantCitationRecord(
                                source_kind="transcript",
                                resource_id=row.resource_id,
                                title=row.title,
                                snippet=row.text.strip()[:240] or row.title,
                                timestamp_ms=None,
                            )
                        )
                        if len(citations) >= 3:
                            break
            if "sealed_meetings" in knowledge_scopes:
                rows = await base._page(
                    _CitationSourceRow,
                    """
                    SELECT m.id AS resource_id, m.display_name AS title, r.text
                    FROM {s}.meetings m
                    JOIN {s}.transcript_revisions r
                        ON r.transcript_id = m.transcript_id AND r.revision = m.sealed_revision
                    WHERE m.project_id = ? AND m.sealed_revision IS NOT NULL
                    ORDER BY m.started_at DESC, m.id DESC
                """,
                    (project_id,),
                    12,
                )
                for row in rows:
                    lowered = row.text.lower()
                    if not tokens or any(tok in lowered for tok in tokens):
                        citations.append(
                            AssistantCitationRecord(
                                source_kind="meeting",
                                resource_id=row.resource_id,
                                title=row.title,
                                snippet=row.text.strip()[:240] or row.title,
                                timestamp_ms=0,
                            )
                        )
                        if len(citations) >= 6:
                            break
            return tuple(citations)

    async def save_assistant_turn_context(
        self,
        *,
        turn_id: str,
        knowledge_scopes: tuple[KnowledgeScope, ...],
        citations: tuple[AssistantCitationRecord, ...],
    ) -> None:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            existing = await base._one(
                _TurnContextRow,
                """
                SELECT knowledge_scopes_json, citations_json
                FROM {s}.assistant_turn_contexts
                WHERE turn_id = ?
            """,
                (turn_id,),
            )
            if existing is not None:
                return
            now = await base.now()
            scopes_json = json.dumps(
                list(knowledge_scopes), ensure_ascii=False, separators=(",", ":")
            )
            citations_json = json.dumps(
                [
                    {
                        "source_kind": c.source_kind,
                        "resource_id": c.resource_id,
                        "title": c.title,
                        "snippet": c.snippet,
                        "timestamp_ms": c.timestamp_ms,
                    }
                    for c in citations
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            await base._execute(
                """
                INSERT INTO {s}.assistant_turn_contexts
                    (turn_id, knowledge_scopes_json, citations_json, created_at)
                VALUES (?, ?, ?, ?)
            """,
                (turn_id, scopes_json, citations_json, now),
            )

    async def load_assistant_turn_context(
        self, *, turn_id: str
    ) -> tuple[tuple[KnowledgeScope, ...], tuple[AssistantCitationRecord, ...]]:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await base._one(
                _TurnContextRow,
                """
                SELECT knowledge_scopes_json, citations_json
                FROM {s}.assistant_turn_contexts
                WHERE turn_id = ?
            """,
                (turn_id,),
            )
            if row is None:
                return (), ()
            scopes = tuple(cast(KnowledgeScope, s) for s in json.loads(row.knowledge_scopes_json))
            citations = tuple(
                AssistantCitationRecord(
                    source_kind=cast(Literal["transcript", "meeting", "lexicon"], c["source_kind"]),
                    resource_id=str(c["resource_id"]),
                    title=str(c["title"]),
                    snippet=str(c["snippet"]),
                    timestamp_ms=None if c.get("timestamp_ms") is None else int(c["timestamp_ms"]),
                )
                for c in json.loads(row.citations_json)
            )
            return scopes, citations

    async def lookup_handoff_receipt(
        self, *, turn_id: str, key: str, intent_digest: str
    ) -> str | None:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            row = await base._one(
                _HandoffReceiptRow,
                """
                SELECT intent_digest, script_id
                FROM {s}.assistant_handoff_receipts
                WHERE scope_id = ? AND key_digest = ?
            """,
                (turn_id, _key_digest(key)),
            )
            if row is None:
                return None
            if row.intent_digest != _digest(["assistant.handoff", intent_digest]):
                raise IdempotencyConflictError
            return row.script_id

    async def record_handoff_receipt(
        self, *, turn_id: str, key: str, intent_digest: str, script_id: str
    ) -> None:
        async with self._versions.transaction() as base:
            assert isinstance(base, _Session)
            now = await base.now()
            await base._execute(
                """
                INSERT INTO {s}.assistant_handoff_receipts
                    (scope_id, key_digest, intent_digest, script_id, created_at)
                VALUES (?, ?, ?, ?, ?)
            """,
                (
                    turn_id,
                    _key_digest(key),
                    _digest(["assistant.handoff", intent_digest]),
                    script_id,
                    now,
                ),
            )
