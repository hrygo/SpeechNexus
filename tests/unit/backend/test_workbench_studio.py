"""End-to-end HTTP and domain tests for PR-06 workbench studio extensions."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from speechnexus_backend.workbench.app import create_app
from speechnexus_backend.workbench.application.assistant import WorkbenchAssistant
from speechnexus_backend.workbench.application.listings import ListingPage, ListingPosition
from speechnexus_backend.workbench.application.llm import LlmProfile
from speechnexus_backend.workbench.application.meetings import MeetingView
from speechnexus_backend.workbench.application.studio import (
    DubbingSegmentSeedInput,
    MeetingMinutesSourceData,
    WorkbenchStudio,
)
from speechnexus_backend.workbench.application.versions import (
    IdempotencyConflictError,
    ResourceNotFoundError,
)
from speechnexus_backend.workbench.domain.assistant import AssistantTurn, ResourcePin
from speechnexus_backend.workbench.domain.exports import ExportJob
from speechnexus_backend.workbench.domain.meetings import Meeting
from speechnexus_backend.workbench.domain.studio import (
    AssistantCitationRecord,
    BookmarkKind,
    DubbingScriptDetailRecord,
    DubbingScriptRecord,
    DubbingSegmentAnnotation,
    DubbingSegmentRecord,
    KnowledgeScope,
    MeetingBookmarkRecord,
    OverviewCounts,
    OverviewDailyTrendBucket,
    OverviewRecentItem,
    OverviewSnapshot,
)
from speechnexus_backend.workbench.domain.versions import RevisionConflictError
from speechnexus_backend.workbench.domain.voices import VoiceCataloguePage, VoiceSummary
from speechnexus_backend.workbench.interfaces.cursors import CursorCodec
from speechnexus_backend.workbench.interfaces.http_studio import create_studio_router

_NOW = datetime(2027, 1, 2, 8, 0, 0, tzinfo=UTC)


class _FakeLlm:
    def __init__(self, *, enabled: bool) -> None:
        self.profile = (
            LlmProfile(
                model="qwen-intranet-32b",
                template_revision=1,
                system_prompt="summarize",
                max_input_characters=100_000,
                max_output_characters=10_000,
                max_output_tokens=2048,
            )
            if enabled
            else None
        )
        self.binding_id = "sha256:" + "a" * 64 if enabled else None

    async def generate(self, request: Any) -> Any:
        raise NotImplementedError


class _FakeTurnStore:
    def __init__(self) -> None:
        self.turns: dict[str, AssistantTurn] = {}

    async def create_turn(
        self,
        *,
        workspace_id: str,
        project_id: str,
        input_text: str,
        voice_id: str,
        voice_revision: int,
        model: str | None,
        profile_id: str | None,
        profile_revision: int | None,
        key: str | None,
    ) -> AssistantTurn:
        turn_id = f"turn-{len(self.turns) + 1:02d}"
        turn = AssistantTurn(
            id=turn_id,
            project_id=project_id,
            status="queued",
            revision=1,
            input_text=input_text,
            voice=ResourcePin(voice_id, voice_revision),
            playback_generation=1,
            created_at=_NOW,
            updated_at=_NOW,
            model=model,
            output_text=None,
            speech_job_id=None,
        )
        self.turns[turn_id] = turn
        return turn

    async def get_turn(self, *, turn_id: str, workspace_id: str) -> AssistantTurn:
        if turn_id not in self.turns:
            raise ResourceNotFoundError
        return self.turns[turn_id]

    async def cancel_current_turn(
        self, *, turn_id: str, workspace_id: str
    ) -> tuple[AssistantTurn, bool]:
        raise NotImplementedError


class _FakeVoices:
    async def list_voices(
        self,
        *,
        workspace_id: str,
        language: str | None = None,
        limit: int = 20,
        after: str | None = None,
    ) -> VoiceCataloguePage:
        return VoiceCataloguePage(
            items=(
                VoiceSummary(
                    voice_id="voice-anchor-01",
                    revision="1",
                    display_name="标准播报女声",
                    source_type="builtin",
                    status="published",
                    languages=("zh-CN",),
                    audio_formats=("wav",),
                ),
            ),
            has_more=False,
            next_cursor=None,
        )


class _FakeRenderUnits:
    async def start_unit(
        self, *, workspace_id: str, unit_id: str, expected_revision: int, key: str | None = None
    ) -> tuple[Any, str]:
        class _Unit:
            id = unit_id
            revision = expected_revision
            updated_at = _NOW

        return _Unit(), "job-take-01"


class _FakeExports:
    async def create_export(
        self,
        *,
        workspace_id: str,
        book_id: str,
        export_format: str,
        expected_casting_revision: int,
        unit_ids: list[str] | None,
        key: str | None,
    ) -> ExportJob:
        return ExportJob.create(
            export_id="export-dub-01",
            book_id=book_id,
            export_format=export_format,
            manifest_revision=expected_casting_revision,
            progress_total=max(1, len(unit_ids or ["seg-1"])),
            now=_NOW,
        )


class _FakeStudioStore:
    def __init__(self) -> None:
        self.scripts: dict[str, DubbingScriptRecord] = {}
        self.segments: dict[str, list[DubbingSegmentRecord]] = {}
        self.bookmarks: dict[str, list[MeetingBookmarkRecord]] = {}
        self.bookmark_keys: dict[tuple[str, str], tuple[str, str]] = {}
        self.contexts: dict[
            str, tuple[tuple[KnowledgeScope, ...], tuple[AssistantCitationRecord, ...]]
        ] = {}
        self.handoff_keys: dict[tuple[str, str], tuple[str, str]] = {}
        self.meeting = Meeting(
            id="meeting-01",
            workspace_id="workspace-default",
            project_id="project-01",
            transcript_id="transcript-01",
            display_name="季度架构评审会",
            save_audio=False,
            started_at=_NOW,
            updated_at=_NOW,
            version=1,
            ended_at=_NOW,
            sealed_revision=1,
            sealed_revision_id="trev-01",
            source_sha256="sha256:" + "b" * 64,
            minutes_id=None,
        )
        self.transcript_text = (
            "[00:05] 张工：我们决定下周三发布新版本。\n"
            "[00:20] 李工：待办我来负责压测回归和回滚演练。\n"
            "[00:45] 张工：当前主要风险是显存碎片告警，需要持续监控。\n"
        )

    async def read_overview(self, *, workspace_id: str) -> OverviewSnapshot:
        days = tuple(
            OverviewDailyTrendBucket(
                date=(_NOW.date() - timedelta(days=6 - i)).isoformat(),
                transcripts_count=1 if i == 6 else 0,
                dubbing_segments_count=len(self.segments),
                meetings_count=1 if i == 6 else 0,
            )
            for i in range(7)
        )
        return OverviewSnapshot(
            workspace_id=workspace_id,
            generated_at=_NOW,
            counts=OverviewCounts(
                active_projects=1,
                transcripts=1,
                dubbing_scripts=len(self.scripts),
                sealed_meetings=1,
            ),
            recent_items=(
                OverviewRecentItem(
                    id="meeting-01",
                    kind="meeting",
                    project_id="project-01",
                    project_name="默认项目",
                    title="季度架构评审会",
                    status="sealed",
                    updated_at=_NOW,
                ),
            ),
            weekly_trend=days,
        )

    async def list_dubbing_scripts(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[DubbingScriptRecord]:
        items = tuple(s for s in self.scripts.values() if s.project_id == project_id)[:limit]
        return ListingPage(items=items, next_position=None)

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
        script_id = f"dub-{len(self.scripts) + 1:02d}"
        chapter_id = f"ch-{len(self.scripts) + 1:02d}"
        segs: list[DubbingSegmentRecord] = []
        for idx, seed in enumerate(initial_segments):
            segs.append(
                DubbingSegmentRecord(
                    id=f"{script_id}-seg-{idx + 1:02d}",
                    script_id=script_id,
                    chapter_id=chapter_id,
                    ordinal=idx,
                    revision=1,
                    status="pending",
                    text=seed.text,
                    voice_id=seed.voice_id or default_voice_id,
                    voice_revision=seed.voice_revision or default_voice_revision,
                    model=default_model,
                    model_binding_id=model_binding_id,
                    model_binding_revision=model_binding_revision,
                    annotation=seed.annotation,
                    take_count=0,
                    latest_speech_job_id=None,
                    saved_asset_id=None,
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
        script = DubbingScriptRecord(
            id=script_id,
            project_id=project_id,
            chapter_id=chapter_id,
            title=title,
            status="draft",
            revision=1,
            segment_count=len(segs),
            created_at=_NOW,
            updated_at=_NOW,
        )
        self.scripts[script_id] = script
        self.segments[script_id] = segs
        return DubbingScriptDetailRecord(script=script, segments=tuple(segs))

    async def get_dubbing_script(
        self, *, workspace_id: str, script_id: str
    ) -> DubbingScriptDetailRecord:
        if script_id not in self.scripts:
            raise ResourceNotFoundError
        return DubbingScriptDetailRecord(
            script=self.scripts[script_id],
            segments=tuple(self.segments[script_id]),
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
        if script_id not in self.scripts:
            raise ResourceNotFoundError
        segs = self.segments[script_id]
        if any(s.ordinal == ordinal for s in segs):
            raise RevisionConflictError(ordinal, ordinal)
        seg = DubbingSegmentRecord(
            id=f"{script_id}-seg-{len(segs) + 1:02d}",
            script_id=script_id,
            chapter_id=self.scripts[script_id].chapter_id,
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
            created_at=_NOW,
            updated_at=_NOW,
        )
        segs.append(seg)
        self.scripts[script_id] = replace(self.scripts[script_id], segment_count=len(segs))
        return seg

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
        for _script_id, segs in self.segments.items():
            for idx, seg in enumerate(segs):
                if seg.id == segment_id:
                    if seg.revision != expected_revision:
                        raise RevisionConflictError(expected_revision, seg.revision)
                    ann = DubbingSegmentAnnotation(
                        speaking_rate=seg.annotation.speaking_rate
                        if speaking_rate is None
                        else speaking_rate,
                        prosody_stability=seg.annotation.prosody_stability
                        if prosody_stability is None
                        else prosody_stability,
                        pause_after_ms=seg.annotation.pause_after_ms
                        if pause_after_ms is None
                        else pause_after_ms,
                        phoneme_overrides=seg.annotation.phoneme_overrides
                        if phoneme_overrides is None
                        else phoneme_overrides,
                        emphasis_spans=seg.annotation.emphasis_spans
                        if emphasis_spans is None
                        else emphasis_spans,
                    )
                    updated = replace(
                        seg,
                        revision=seg.revision + 1,
                        text=seg.text if text is None else text,
                        voice_id=seg.voice_id if voice_id is None else voice_id,
                        voice_revision=seg.voice_revision
                        if voice_revision is None
                        else voice_revision,
                        annotation=ann,
                    )
                    segs[idx] = updated
                    return updated
        raise ResourceNotFoundError

    async def list_project_meetings(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[MeetingView]:
        if project_id != "project-01":
            return ListingPage(items=(), next_position=None)
        return ListingPage(items=(MeetingView(meeting=self.meeting),), next_position=None)

    async def list_meeting_bookmarks(
        self, *, workspace_id: str, meeting_id: str
    ) -> tuple[MeetingBookmarkRecord, ...]:
        if meeting_id != self.meeting.id:
            raise ResourceNotFoundError
        return tuple(self.bookmarks.get(meeting_id, []))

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
        if meeting_id != self.meeting.id:
            raise ResourceNotFoundError
        intent = f"{kind}|{timestamp_ms}|{note}"
        if key is not None and (meeting_id, key) in self.bookmark_keys:
            prev_intent, prev_id = self.bookmark_keys[(meeting_id, key)]
            if prev_intent != intent:
                raise IdempotencyConflictError
            return next(b for b in self.bookmarks[meeting_id] if b.id == prev_id)
        items = self.bookmarks.setdefault(meeting_id, [])
        item = MeetingBookmarkRecord(
            id=f"bmk-{len(items) + 1:02d}",
            meeting_id=meeting_id,
            project_id=self.meeting.project_id,
            kind=kind,
            timestamp_ms=timestamp_ms,
            utterance_id=utterance_id,
            speaker_label=speaker_label,
            assignee_label=assignee_label,
            note=note,
            checked=False,
            created_at=_NOW,
            updated_at=_NOW,
        )
        items.append(item)
        if key is not None:
            self.bookmark_keys[(meeting_id, key)] = (intent, item.id)
        return item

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
        items = self.bookmarks.get(meeting_id, [])
        for idx, item in enumerate(items):
            if item.id == bookmark_id:
                updated = replace(
                    item,
                    checked=item.checked if checked is None else checked,
                    note=item.note if note is None else note,
                    assignee_label=assignee_label if assignee_label_set else item.assignee_label,
                )
                items[idx] = updated
                return updated
        raise ResourceNotFoundError

    async def load_meeting_minutes_source(
        self, *, workspace_id: str, meeting_id: str
    ) -> MeetingMinutesSourceData:
        if meeting_id != self.meeting.id:
            raise ResourceNotFoundError
        return MeetingMinutesSourceData(
            meeting_id=self.meeting.id,
            transcript_id=self.meeting.transcript_id,
            source_revision=1,
            transcript_text=self.transcript_text,
            bookmarks=tuple(self.bookmarks.get(meeting_id, [])),
            minutes_status=None,
            minutes_text=None,
        )

    async def search_project_citations(
        self,
        *,
        workspace_id: str,
        project_id: str,
        query_text: str,
        knowledge_scopes: tuple[KnowledgeScope, ...],
    ) -> tuple[AssistantCitationRecord, ...]:
        return (
            AssistantCitationRecord(
                source_kind="meeting",
                resource_id=self.meeting.id,
                title=self.meeting.display_name,
                snippet="我们决定下周三发布新版本。",
                timestamp_ms=5000,
            ),
        )

    async def save_assistant_turn_context(
        self,
        *,
        turn_id: str,
        knowledge_scopes: tuple[KnowledgeScope, ...],
        citations: tuple[AssistantCitationRecord, ...],
    ) -> None:
        self.contexts[turn_id] = (knowledge_scopes, citations)

    async def load_assistant_turn_context(
        self, *, turn_id: str
    ) -> tuple[tuple[KnowledgeScope, ...], tuple[AssistantCitationRecord, ...]]:
        return self.contexts.get(turn_id, ((), ()))

    async def lookup_handoff_receipt(
        self, *, turn_id: str, key: str, intent_digest: str
    ) -> str | None:
        pair = self.handoff_keys.get((turn_id, key))
        if pair is None:
            return None
        if pair[0] != intent_digest:
            raise IdempotencyConflictError
        return pair[1]

    async def record_handoff_receipt(
        self, *, turn_id: str, key: str, intent_digest: str, script_id: str
    ) -> None:
        self.handoff_keys[(turn_id, key)] = (intent_digest, script_id)


def _client(*, llm_enabled: bool = False) -> tuple[TestClient, _FakeStudioStore, _FakeTurnStore]:
    store = _FakeStudioStore()
    turn_store = _FakeTurnStore()
    assistant = WorkbenchAssistant(turn_store, _FakeLlm(enabled=llm_enabled))
    studio = WorkbenchStudio(
        store,
        voices=_FakeVoices(),  # type: ignore[arg-type]
        render_units=_FakeRenderUnits(),  # type: ignore[arg-type]
        exports=_FakeExports(),  # type: ignore[arg-type]
        assistant=assistant,
        llm_enabled=llm_enabled,
    )
    app = create_app(
        versions=None,
        studio=studio,
        default_workspace_id="workspace-default",
        deployment_id="dep-test",
        cursor_key=b"0123456789abcdef0123456789abcdef",
        max_json_bytes=262_144,
        body_timeout_seconds=5.0,
    )
    return TestClient(app), store, turn_store


def test_overview_and_dubbing_script_full_lifecycle_including_srt_and_cas_red_test() -> None:
    client, _, _ = _client(llm_enabled=False)

    # 1. Overview
    ov = client.get("/v1/workbench/overview")
    assert ov.status_code == 200
    ov_body = ov.json()
    assert ov_body["voice_catalogue_status"] == "ready"
    assert len(ov_body["weekly_trend"]) == 7
    assert ov_body["featured_voices"][0]["voice_id"] == "voice-anchor-01"

    # 2. Create 2-layer dubbing script
    created = client.post(
        "/v1/workbench/projects/project-01/dubbing-scripts",
        headers={"Idempotency-Key": "idem-script-01"},
        json={
            "title": "季度播报脚本",
            "default_voice": {"id": "voice-anchor-01", "revision": "1"},
            "default_model": "tts-quality-v1",
            "model_binding": {"id": "binding-tts-01", "revision": "1"},
            "initial_segments": [
                {
                    "text": "各位同事大家好。",
                    "speaking_rate": 1.0,
                    "pause_after_ms": 400,
                    "phoneme_overrides": [{"span": "重", "pinyin": "chong2"}],
                }
            ],
        },
    )
    assert created.status_code == 201
    script_id = created.json()["script"]["id"]
    seg1_id = created.json()["segments"][0]["id"]

    # 3. List & Get script
    listed = client.get("/v1/workbench/projects/project-01/dubbing-scripts")
    assert listed.status_code == 200
    assert listed.json()["data"][0]["id"] == script_id

    fetched = client.get(f"/v1/workbench/dubbing-scripts/{script_id}")
    assert fetched.status_code == 200
    assert len(fetched.json()["segments"]) == 1

    # 4. Append second segment
    seg2 = client.post(
        f"/v1/workbench/dubbing-scripts/{script_id}/segments",
        headers={"Idempotency-Key": "idem-seg-02"},
        json={
            "ordinal": 1,
            "text": "下面播报季度重点进展。",
            "voice": {"id": "voice-anchor-01", "revision": "1"},
            "model": "tts-quality-v1",
            "model_binding": {"id": "binding-tts-01", "revision": "1"},
            "pause_after_ms": 350,
        },
    )
    assert seg2.status_code == 201

    # 5. Red-test: stale expected_revision rejected with 409 revision_conflict
    stale = client.patch(
        f"/v1/workbench/dubbing-segments/{seg1_id}",
        json={"expected_revision": "99", "text": "错误版本覆盖"},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "revision_conflict"

    # 6. Valid CAS patch advances revision to 2
    patched = client.patch(
        f"/v1/workbench/dubbing-segments/{seg1_id}",
        json={"expected_revision": "1", "text": "各位同事上午好。", "pause_after_ms": 500},
    )
    assert patched.status_code == 200
    assert patched.json()["revision"] == "2"
    assert patched.json()["pause_after_ms"] == 500

    # 7. Take & Audio Export & SRT Export
    take = client.post(
        f"/v1/workbench/dubbing-segments/{seg1_id}/takes",
        headers={"Idempotency-Key": "idem-take-01"},
        json={"expected_revision": "2"},
    )
    assert take.status_code == 202
    assert take.json()["speech_job_id"] == "job-take-01"

    exp = client.post(
        f"/v1/workbench/dubbing-scripts/{script_id}/exports",
        headers={"Idempotency-Key": "idem-exp-01"},
        json={"format": "wav", "expected_revision": "1", "segment_ids": [seg1_id]},
    )
    assert exp.status_code == 202
    assert exp.json()["book_id"] == script_id

    srt = client.get(f"/v1/workbench/dubbing-scripts/{script_id}/srt")
    assert srt.status_code == 200
    srt_body = srt.json()
    assert len(srt_body["cues"]) == 2
    assert srt_body["cues"][0]["start_ms"] == 0
    assert srt_body["cues"][1]["start_ms"] == srt_body["cues"][0]["end_ms"] + 500
    assert "-->" in srt_body["srt_text"]


def test_meetings_bookmarks_and_offline_structured_minutes_without_llm() -> None:
    client, _, _ = _client(llm_enabled=False)

    listed = client.get("/v1/workbench/projects/project-01/meetings")
    assert listed.status_code == 200
    assert listed.json()["data"][0]["id"] == "meeting-01"

    created = client.post(
        "/v1/workbench/meetings/meeting-01/bookmarks",
        headers={"Idempotency-Key": "idem-bmk-01"},
        json={
            "kind": "action_item",
            "timestamp_ms": 20000,
            "note": "完成回滚演练记录",
            "assignee_label": "李工",
        },
    )
    assert created.status_code == 201
    bmk_id = created.json()["id"]

    # Red-test: same Idempotency-Key with different note -> 409 idempotency_conflict
    conflict = client.post(
        "/v1/workbench/meetings/meeting-01/bookmarks",
        headers={"Idempotency-Key": "idem-bmk-01"},
        json={"kind": "action_item", "timestamp_ms": 20000, "note": "篡改内容"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "idempotency_conflict"

    # Toggle checked state
    patched = client.patch(
        f"/v1/workbench/meetings/meeting-01/bookmarks/{bmk_id}",
        json={"checked": True, "assignee_label": "王工"},
    )
    assert patched.status_code == 200
    assert patched.json()["checked"] is True
    assert patched.json()["assignee_label"] == "王工"

    bmks = client.get("/v1/workbench/meetings/meeting-01/bookmarks")
    assert bmks.status_code == 200
    assert len(bmks.json()["data"]) == 1

    # Structured minutes works 100% deterministically even when intranet LLM is disabled
    minutes = client.get("/v1/workbench/meetings/meeting-01/structured-minutes")
    assert minutes.status_code == 200
    body = minutes.json()
    assert body["llm_summary_status"] == "disabled"
    assert body["minutes_text"] is None
    assert len(body["speaker_shares"]) == 2
    assert any(item["bookmark_id"] == bmk_id and item["checked"] for item in body["action_items"])
    assert len(body["decisions"]) >= 1
    assert len(body["risks"]) >= 1


def test_grounded_assistant_disabled_red_test_and_dubbing_handoff() -> None:
    # Red-test 1: Disabled intranet LLM refuses grounded turn creation before writing anything
    disabled_client, disabled_store, disabled_turns = _client(llm_enabled=False)
    refused = disabled_client.post(
        "/v2/workbench/projects/project-01/assistant-turns",
        headers={"Idempotency-Key": "idem-turn-disabled"},
        json={
            "input_text": "总结会议决议",
            "voice": {"id": "voice-anchor-01", "revision": "1"},
            "knowledge_scopes": ["sealed_meetings"],
        },
    )
    assert refused.status_code == 503
    assert refused.json()["error"]["code"] == "llm_disabled"
    assert disabled_turns.turns == {}
    assert disabled_store.contexts == {}

    # Enabled intranet LLM creates grounded turn with citations
    client, _, turn_store = _client(llm_enabled=True)
    created = client.post(
        "/v2/workbench/projects/project-01/assistant-turns",
        headers={"Idempotency-Key": "idem-turn-01"},
        json={
            "input_text": "总结会议决议",
            "voice": {"id": "voice-anchor-01", "revision": "1"},
            "knowledge_scopes": ["project_transcripts", "sealed_meetings"],
        },
    )
    assert created.status_code == 202
    turn_id = created.json()["turn"]["id"]
    assert len(created.json()["citations"]) == 1

    fetched = client.get(f"/v2/workbench/assistant-turns/{turn_id}")
    assert fetched.status_code == 200
    assert fetched.json()["citations"][0]["resource_id"] == "meeting-01"

    # Red-test 2: Handoff on unanswered turn (output_text is None) fails with 422 invalid_change
    empty_handoff = client.post(
        f"/v1/workbench/assistant-turns/{turn_id}/dubbing-handoff",
        headers={"Idempotency-Key": "idem-handoff-empty"},
        json={
            "default_model": "tts-quality-v1",
            "model_binding": {"id": "binding-tts-01", "revision": "1"},
        },
    )
    assert empty_handoff.status_code == 422
    assert empty_handoff.json()["error"]["code"] == "invalid_change"

    # Complete turn output_text -> handoff splits into 2 dubbing segments + replays on same key
    turn_store.turns[turn_id] = replace(
        turn_store.turns[turn_id],
        status="succeeded",
        output_text="下周三发布新版本。李工负责压测回归。",
        speech_job_id="job-ans-01",
    )
    handoff = client.post(
        f"/v1/workbench/assistant-turns/{turn_id}/dubbing-handoff",
        headers={"Idempotency-Key": "idem-handoff-ok"},
        json={
            "title": "问答播报脚本",
            "default_model": "tts-quality-v1",
            "model_binding": {"id": "binding-tts-01", "revision": "1"},
        },
    )
    assert handoff.status_code == 201
    assert len(handoff.json()["segments"]) == 2
    replayed = client.post(
        f"/v1/workbench/assistant-turns/{turn_id}/dubbing-handoff",
        headers={"Idempotency-Key": "idem-handoff-ok"},
        json={
            "title": "问答播报脚本",
            "default_model": "tts-quality-v1",
            "model_binding": {"id": "binding-tts-01", "revision": "1"},
        },
    )
    assert replayed.status_code == 201
    assert replayed.json()["script"]["id"] == handoff.json()["script"]["id"]


def test_unconfigured_studio_routes_return_503() -> None:
    cursor_key = b"0123456789abcdef0123456789abcdef"
    app = create_app(
        versions=None,
        studio=None,
        default_workspace_id="workspace-default",
        deployment_id="dep-test",
        cursor_key=cursor_key,
        max_json_bytes=262_144,
        body_timeout_seconds=5.0,
    )
    app.include_router(
        create_studio_router(
            None,
            default_workspace_id="workspace-default",
            cursor=CursorCodec("dep-test", cursor_key),
            max_json_bytes=262_144,
            body_timeout_seconds=5.0,
        )
    )
    client = TestClient(app)
    assert client.get("/v1/workbench/overview").status_code == 503
    assert client.get("/v1/workbench/projects/project-01/meetings").status_code == 503
    assert client.get("/v1/workbench/meetings/meeting-01/structured-minutes").status_code == 503
