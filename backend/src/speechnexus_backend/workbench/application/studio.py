"""Application service for workbench overview, dubbing, bookmarks, and grounded Q&A."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from speechnexus_backend.workbench.application.assistant import WorkbenchAssistant
from speechnexus_backend.workbench.application.exports import WorkbenchExports
from speechnexus_backend.workbench.application.listings import ListingPage, ListingPosition
from speechnexus_backend.workbench.application.meetings import MeetingView
from speechnexus_backend.workbench.application.render_units import WorkbenchRenderUnits
from speechnexus_backend.workbench.application.voices import (
    VoiceCatalogueUnavailableError,
    WorkbenchVoices,
)
from speechnexus_backend.workbench.domain.exports import ExportJob
from speechnexus_backend.workbench.domain.studio import (
    VALID_BOOKMARK_KINDS,
    VALID_KNOWLEDGE_SCOPES,
    AssistantCitationRecord,
    BookmarkKind,
    DubbingScriptDetailRecord,
    DubbingScriptRecord,
    DubbingSegmentAnnotation,
    DubbingSegmentRecord,
    DubbingSrtDocument,
    DubbingTakeRecord,
    GroundedAssistantTurnRecord,
    KnowledgeScope,
    LlmSummaryStatus,
    MeetingBookmarkRecord,
    OverviewSnapshot,
    StructuredMinutesDocument,
    build_dubbing_srt,
    extract_structured_minutes,
    split_text_for_dubbing_handoff,
)
from speechnexus_backend.workbench.domain.versions import InvalidVersionChangeError


def _check_key(key: str | None) -> None:
    if key is not None and not 8 <= len(key) <= 128:
        raise InvalidVersionChangeError("invalid workbench request key")


@dataclass(frozen=True, slots=True)
class DubbingSegmentSeedInput:
    text: str
    voice_id: str | None
    voice_revision: int | None
    annotation: DubbingSegmentAnnotation


@dataclass(frozen=True, slots=True)
class MeetingMinutesSourceData:
    meeting_id: str
    transcript_id: str
    source_revision: int
    transcript_text: str
    bookmarks: tuple[MeetingBookmarkRecord, ...]
    minutes_status: str | None
    minutes_text: str | None


class WorkbenchStudioStore(Protocol):
    async def read_overview(self, *, workspace_id: str) -> OverviewSnapshot: ...

    async def list_dubbing_scripts(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[DubbingScriptRecord]: ...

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
    ) -> DubbingScriptDetailRecord: ...

    async def get_dubbing_script(
        self, *, workspace_id: str, script_id: str
    ) -> DubbingScriptDetailRecord: ...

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
    ) -> DubbingSegmentRecord: ...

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
    ) -> DubbingSegmentRecord: ...

    async def list_project_meetings(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[MeetingView]: ...

    async def list_meeting_bookmarks(
        self, *, workspace_id: str, meeting_id: str
    ) -> tuple[MeetingBookmarkRecord, ...]: ...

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
    ) -> MeetingBookmarkRecord: ...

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
    ) -> MeetingBookmarkRecord: ...

    async def load_meeting_minutes_source(
        self, *, workspace_id: str, meeting_id: str
    ) -> MeetingMinutesSourceData: ...

    async def search_project_citations(
        self,
        *,
        workspace_id: str,
        project_id: str,
        query_text: str,
        knowledge_scopes: tuple[KnowledgeScope, ...],
    ) -> tuple[AssistantCitationRecord, ...]: ...

    async def save_assistant_turn_context(
        self,
        *,
        turn_id: str,
        knowledge_scopes: tuple[KnowledgeScope, ...],
        citations: tuple[AssistantCitationRecord, ...],
    ) -> None: ...

    async def load_assistant_turn_context(
        self, *, turn_id: str
    ) -> tuple[tuple[KnowledgeScope, ...], tuple[AssistantCitationRecord, ...]]: ...

    async def lookup_handoff_receipt(
        self, *, turn_id: str, key: str, intent_digest: str
    ) -> str | None: ...

    async def record_handoff_receipt(
        self, *, turn_id: str, key: str, intent_digest: str, script_id: str
    ) -> None: ...


class WorkbenchStudio:
    """High-level orchestration over workbench studio extensions and existing engines."""

    def __init__(
        self,
        store: WorkbenchStudioStore,
        *,
        voices: WorkbenchVoices | None = None,
        render_units: WorkbenchRenderUnits | None = None,
        exports: WorkbenchExports | None = None,
        assistant: WorkbenchAssistant | None = None,
        llm_enabled: bool = False,
    ) -> None:
        self._store = store
        self._voices = voices
        self._render_units = render_units
        self._exports = exports
        self._assistant = assistant
        self._llm_enabled = llm_enabled

    async def get_overview(
        self, *, workspace_id: str
    ) -> tuple[OverviewSnapshot, str, list[dict[str, Any]]]:
        snapshot = await self._store.read_overview(workspace_id=workspace_id)
        if self._voices is None:
            return snapshot, "unavailable", []
        try:
            page = await self._voices.list_voices(
                workspace_id=workspace_id, language=None, limit=6, after=None
            )
        except VoiceCatalogueUnavailableError:
            return snapshot, "unavailable", []
        featured = [
            {
                "voice_id": item.voice_id,
                "revision": str(item.revision),
                "display_name": item.display_name,
                "source_type": item.source_type,
                "status": item.status,
                "languages": list(item.languages),
                "audio_formats": list(item.audio_formats),
            }
            for item in page.items[:6]
        ]
        return snapshot, "ready", featured

    async def list_dubbing_scripts(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[DubbingScriptRecord]:
        return await self._store.list_dubbing_scripts(
            workspace_id=workspace_id, project_id=project_id, limit=limit, after=after
        )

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
        _check_key(key)
        if not title.strip():
            raise InvalidVersionChangeError("dubbing script title cannot be blank")
        return await self._store.create_dubbing_script(
            workspace_id=workspace_id,
            project_id=project_id,
            title=title.strip(),
            default_voice_id=default_voice_id,
            default_voice_revision=default_voice_revision,
            default_model=default_model,
            model_binding_id=model_binding_id,
            model_binding_revision=model_binding_revision,
            initial_segments=initial_segments,
            key=key,
        )

    async def get_dubbing_script(
        self, *, workspace_id: str, script_id: str
    ) -> DubbingScriptDetailRecord:
        return await self._store.get_dubbing_script(workspace_id=workspace_id, script_id=script_id)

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
        _check_key(key)
        if not text.strip():
            raise InvalidVersionChangeError("dubbing segment text cannot be blank")
        return await self._store.create_dubbing_segment(
            workspace_id=workspace_id,
            script_id=script_id,
            ordinal=ordinal,
            text=text.strip(),
            voice_id=voice_id,
            voice_revision=voice_revision,
            model=model,
            model_binding_id=model_binding_id,
            model_binding_revision=model_binding_revision,
            annotation=annotation,
            key=key,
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
        _check_key(key)
        if text is not None and not text.strip():
            raise InvalidVersionChangeError("dubbing segment text cannot be blank")
        return await self._store.update_dubbing_segment(
            workspace_id=workspace_id,
            segment_id=segment_id,
            expected_revision=expected_revision,
            text=None if text is None else text.strip(),
            voice_id=voice_id,
            voice_revision=voice_revision,
            speaking_rate=speaking_rate,
            prosody_stability=prosody_stability,
            pause_after_ms=pause_after_ms,
            phoneme_overrides=phoneme_overrides,
            emphasis_spans=emphasis_spans,
            key=key,
        )

    async def create_dubbing_segment_take(
        self,
        *,
        workspace_id: str,
        segment_id: str,
        expected_revision: int,
        key: str | None,
    ) -> DubbingTakeRecord:
        _check_key(key)
        if self._render_units is None:
            raise RuntimeError("workbench_unavailable")
        unit, speech_job_id = await self._render_units.start_unit(
            workspace_id=workspace_id,
            unit_id=segment_id,
            expected_revision=expected_revision,
            key=key,
        )
        take_id = f"take-{unit.id}-r{unit.revision}"
        return DubbingTakeRecord(
            take_id=take_id,
            segment_id=unit.id,
            segment_revision=unit.revision,
            speech_job_id=speech_job_id,
            status="generating",
            created_at=unit.updated_at,
        )

    async def create_dubbing_export(
        self,
        *,
        workspace_id: str,
        script_id: str,
        export_format: str,
        expected_revision: int,
        segment_ids: list[str] | None,
        key: str | None,
    ) -> ExportJob:
        _check_key(key)
        if self._exports is None:
            raise RuntimeError("workbench_unavailable")
        return await self._exports.create_export(
            workspace_id=workspace_id,
            book_id=script_id,
            export_format=export_format,
            expected_casting_revision=expected_revision,
            unit_ids=segment_ids,
            key=key,
        )

    async def export_dubbing_srt(self, *, workspace_id: str, script_id: str) -> DubbingSrtDocument:
        detail = await self._store.get_dubbing_script(
            workspace_id=workspace_id, script_id=script_id
        )
        return build_dubbing_srt(detail)

    async def list_project_meetings(
        self,
        *,
        workspace_id: str,
        project_id: str,
        limit: int,
        after: ListingPosition | None,
    ) -> ListingPage[MeetingView]:
        return await self._store.list_project_meetings(
            workspace_id=workspace_id, project_id=project_id, limit=limit, after=after
        )

    async def list_meeting_bookmarks(
        self, *, workspace_id: str, meeting_id: str
    ) -> tuple[MeetingBookmarkRecord, ...]:
        return await self._store.list_meeting_bookmarks(
            workspace_id=workspace_id, meeting_id=meeting_id
        )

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
        _check_key(key)
        if kind not in VALID_BOOKMARK_KINDS or not note.strip():
            raise InvalidVersionChangeError("invalid meeting bookmark")
        return await self._store.create_meeting_bookmark(
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            kind=kind,
            timestamp_ms=timestamp_ms,
            note=note.strip(),
            utterance_id=utterance_id,
            speaker_label=speaker_label,
            assignee_label=assignee_label,
            key=key,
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
        if note is not None and not note.strip():
            raise InvalidVersionChangeError("bookmark note cannot be blank")
        return await self._store.update_meeting_bookmark(
            workspace_id=workspace_id,
            meeting_id=meeting_id,
            bookmark_id=bookmark_id,
            checked=checked,
            note=None if note is None else note.strip(),
            assignee_label_set=assignee_label_set,
            assignee_label=assignee_label,
        )

    async def get_structured_minutes(
        self, *, workspace_id: str, meeting_id: str
    ) -> StructuredMinutesDocument:
        source = await self._store.load_meeting_minutes_source(
            workspace_id=workspace_id, meeting_id=meeting_id
        )
        llm_status: LlmSummaryStatus
        if source.minutes_status == "succeeded" and source.minutes_text is not None:
            llm_status = "ready"
        elif source.minutes_status in {"queued", "running"}:
            llm_status = "pending"
        elif source.minutes_status in {"failed", "cancelled", "expired"}:
            llm_status = "failed"
        elif not self._llm_enabled:
            llm_status = "disabled"
        else:
            llm_status = "pending"
        return extract_structured_minutes(
            meeting_id=source.meeting_id,
            transcript_id=source.transcript_id,
            source_revision=source.source_revision,
            transcript_text=source.transcript_text,
            bookmarks=source.bookmarks,
            llm_summary_status=llm_status,
            minutes_text=source.minutes_text if llm_status == "ready" else None,
        )

    async def create_grounded_assistant_turn(
        self,
        *,
        workspace_id: str,
        project_id: str,
        input_text: str,
        voice_id: str,
        voice_revision: int,
        knowledge_scopes: tuple[KnowledgeScope, ...],
        model: str | None,
        profile_id: str | None,
        profile_revision: int | None,
        key: str | None,
    ) -> GroundedAssistantTurnRecord:
        _check_key(key)
        if any(scope not in VALID_KNOWLEDGE_SCOPES for scope in knowledge_scopes):
            raise InvalidVersionChangeError("unsupported knowledge scope")
        if self._assistant is None:
            raise RuntimeError("workbench_unavailable")
        # Enforce disabled intranet LLM check before writing any context row.
        turn = await self._assistant.create_turn(
            workspace_id=workspace_id,
            project_id=project_id,
            input_text=input_text,
            voice_id=voice_id,
            voice_revision=voice_revision,
            model=model,
            profile_id=profile_id,
            profile_revision=profile_revision,
            key=key,
        )
        scopes = knowledge_scopes or ("project_transcripts", "sealed_meetings")
        citations = await self._store.search_project_citations(
            workspace_id=workspace_id,
            project_id=project_id,
            query_text=input_text,
            knowledge_scopes=scopes,
        )
        await self._store.save_assistant_turn_context(
            turn_id=turn.id,
            knowledge_scopes=scopes,
            citations=citations,
        )
        return GroundedAssistantTurnRecord(
            turn=turn,
            knowledge_scopes=scopes,
            citations=citations,
        )

    async def get_grounded_assistant_turn(
        self, *, workspace_id: str, turn_id: str
    ) -> GroundedAssistantTurnRecord:
        if self._assistant is None:
            raise RuntimeError("workbench_unavailable")
        turn = await self._assistant.get_turn(turn_id=turn_id, workspace_id=workspace_id)
        scopes, citations = await self._store.load_assistant_turn_context(turn_id=turn.id)
        return GroundedAssistantTurnRecord(
            turn=turn,
            knowledge_scopes=scopes,
            citations=citations,
        )

    async def handoff_assistant_turn_to_dubbing(
        self,
        *,
        workspace_id: str,
        turn_id: str,
        title: str | None,
        default_model: str,
        model_binding_id: str,
        model_binding_revision: int,
        key: str | None,
    ) -> DubbingScriptDetailRecord:
        _check_key(key)
        if self._assistant is None:
            raise RuntimeError("workbench_unavailable")
        turn = await self._assistant.get_turn(turn_id=turn_id, workspace_id=workspace_id)
        segments_text = split_text_for_dubbing_handoff(turn.output_text)
        resolved_title = (title or f"问答转配音 · {turn.input_text[:28]}").strip()[:256]
        intent_digest = (
            f"{resolved_title}|{default_model}|{model_binding_id}|{model_binding_revision}"
        )
        if key is not None:
            existing_script_id = await self._store.lookup_handoff_receipt(
                turn_id=turn.id, key=key, intent_digest=intent_digest
            )
            if existing_script_id is not None:
                return await self._store.get_dubbing_script(
                    workspace_id=workspace_id, script_id=existing_script_id
                )
        seeds = tuple(
            DubbingSegmentSeedInput(
                text=part,
                voice_id=turn.voice.id,
                voice_revision=turn.voice.revision,
                annotation=DubbingSegmentAnnotation(),
            )
            for part in segments_text
        )
        detail = await self._store.create_dubbing_script(
            workspace_id=workspace_id,
            project_id=turn.project_id,
            title=resolved_title,
            default_voice_id=turn.voice.id,
            default_voice_revision=turn.voice.revision,
            default_model=default_model,
            model_binding_id=model_binding_id,
            model_binding_revision=model_binding_revision,
            initial_segments=seeds,
            key=None,
        )
        if key is not None:
            await self._store.record_handoff_receipt(
                turn_id=turn.id,
                key=key,
                intent_digest=intent_digest,
                script_id=detail.script.id,
            )
        return detail
