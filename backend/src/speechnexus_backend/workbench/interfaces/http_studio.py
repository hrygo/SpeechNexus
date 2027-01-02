"""Generated HTTP router for workbench overview, dubbing, bookmarks, and grounded Q&A."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, cast

from fastapi import APIRouter, Request
from speechnexus_contracts.workbench import parse
from speechnexus_contracts.workbench_http import contract, validate_response
from starlette.responses import JSONResponse, Response

from speechnexus_backend.workbench.application.llm import LlmError
from speechnexus_backend.workbench.application.studio import (
    DubbingSegmentSeedInput,
    WorkbenchStudio,
)
from speechnexus_backend.workbench.application.version_ports import VersionStoreError
from speechnexus_backend.workbench.application.versions import (
    IdempotencyConflictError,
    ResourceNotFoundError,
)
from speechnexus_backend.workbench.domain.assistant import AssistantStateConflictError
from speechnexus_backend.workbench.domain.studio import (
    DubbingScriptDetailRecord,
    DubbingScriptRecord,
    DubbingSegmentAnnotation,
    DubbingSegmentRecord,
    DubbingSrtDocument,
    DubbingTakeRecord,
    EmphasisSpan,
    GroundedAssistantTurnRecord,
    MeetingBookmarkRecord,
    PhonemeOverride,
    StructuredMinutesDocument,
)
from speechnexus_backend.workbench.domain.versions import (
    InvalidVersionChangeError,
    RevisionConflictError,
)
from speechnexus_backend.workbench.interfaces.assistant_views import assistant_turn_payload
from speechnexus_backend.workbench.interfaces.cursors import CursorCodec, InvalidCursorError
from speechnexus_backend.workbench.interfaces.export_views import export_job_payload
from speechnexus_backend.workbench.interfaces.http_ingress import (
    IngressError,
    default_limit,
    read_envelope,
    request_id,
    validate_limits,
)
from speechnexus_backend.workbench.interfaces.http_versions import (
    LLM_CODES,
    _error,
    _unexpected_error,
)
from speechnexus_backend.workbench.interfaces.meeting_views import meeting_payload

OPERATIONS = frozenset(
    {
        "getWorkbenchOverview",
        "listDubbingScripts",
        "createDubbingScript",
        "getDubbingScript",
        "createDubbingSegment",
        "updateDubbingSegment",
        "createDubbingSegmentTake",
        "createDubbingExport",
        "exportDubbingScriptSrt",
        "listProjectMeetings",
        "listMeetingBookmarks",
        "createMeetingBookmark",
        "updateMeetingBookmark",
        "getMeetingStructuredMinutes",
        "createGroundedAssistantTurn",
        "getGroundedAssistantTurn",
        "handoffAssistantTurnToDubbing",
    }
)


def _ts(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _script_payload(script: DubbingScriptRecord) -> dict[str, Any]:
    return {
        "object": "nexus.dubbing_script",
        "id": script.id,
        "project_id": script.project_id,
        "title": script.title,
        "status": script.status,
        "revision": str(script.revision),
        "segment_count": script.segment_count,
        "created_at": _ts(script.created_at),
        "updated_at": _ts(script.updated_at),
    }


def _segment_payload(seg: DubbingSegmentRecord) -> dict[str, Any]:
    return {
        "object": "nexus.dubbing_segment",
        "id": seg.id,
        "script_id": seg.script_id,
        "ordinal": seg.ordinal,
        "revision": str(seg.revision),
        "status": seg.status,
        "text": seg.text,
        "voice": {"id": seg.voice_id, "revision": str(seg.voice_revision)},
        "model": seg.model,
        "model_binding": {
            "id": seg.model_binding_id,
            "revision": str(seg.model_binding_revision),
        },
        "speaking_rate": seg.annotation.speaking_rate,
        "prosody_stability": seg.annotation.prosody_stability,
        "pause_after_ms": seg.annotation.pause_after_ms,
        "phoneme_overrides": [
            {"span": item.span, "pinyin": item.pinyin} for item in seg.annotation.phoneme_overrides
        ],
        "emphasis_spans": [
            {"start": item.start, "end": item.end, "level": item.level}
            for item in seg.annotation.emphasis_spans
        ],
        "take_count": seg.take_count,
        "latest_speech_job_id": seg.latest_speech_job_id,
        "saved_asset_id": seg.saved_asset_id,
        "created_at": _ts(seg.created_at),
        "updated_at": _ts(seg.updated_at),
    }


def _detail_payload(detail: DubbingScriptDetailRecord) -> Any:
    return parse(
        "DubbingScriptDetail",
        cast(
            Any,
            {
                "object": "nexus.dubbing_script_detail",
                "script": _script_payload(detail.script),
                "segments": [_segment_payload(seg) for seg in detail.segments],
            },
        ),
    )


def _take_payload(take: DubbingTakeRecord) -> Any:
    return parse(
        "DubbingTakeAccepted",
        cast(
            Any,
            {
                "object": "nexus.dubbing_take",
                "take_id": take.take_id,
                "segment_id": take.segment_id,
                "segment_revision": str(take.segment_revision),
                "speech_job_id": take.speech_job_id,
                "status": take.status,
                "created_at": _ts(take.created_at),
            },
        ),
    )


def _srt_payload(doc: DubbingSrtDocument) -> Any:
    return parse(
        "DubbingSrtExport",
        cast(
            Any,
            {
                "object": "nexus.dubbing_srt",
                "script_id": doc.script_id,
                "title": doc.title,
                "revision": str(doc.revision),
                "total_duration_ms": doc.total_duration_ms,
                "srt_text": doc.srt_text,
                "cues": [
                    {
                        "index": cue.index,
                        "segment_id": cue.segment_id,
                        "start_ms": cue.start_ms,
                        "end_ms": cue.end_ms,
                        "text": cue.text,
                    }
                    for cue in doc.cues
                ],
            },
        ),
    )


def _bookmark_payload(item: MeetingBookmarkRecord) -> Any:
    return parse(
        "MeetingBookmark",
        cast(
            Any,
            {
                "object": "nexus.meeting_bookmark",
                "id": item.id,
                "meeting_id": item.meeting_id,
                "kind": item.kind,
                "timestamp_ms": item.timestamp_ms,
                "utterance_id": item.utterance_id,
                "speaker_label": item.speaker_label,
                "assignee_label": item.assignee_label,
                "note": item.note,
                "checked": item.checked,
                "created_at": _ts(item.created_at),
                "updated_at": _ts(item.updated_at),
            },
        ),
    )


def _structured_minutes_payload(doc: StructuredMinutesDocument) -> Any:
    return parse(
        "MeetingStructuredMinutes",
        cast(
            Any,
            {
                "object": "nexus.meeting_structured_minutes",
                "meeting_id": doc.meeting_id,
                "transcript_id": doc.transcript_id,
                "source_revision": str(doc.source_revision),
                "llm_summary_status": doc.llm_summary_status,
                "minutes_text": doc.minutes_text,
                "speaker_shares": [
                    {
                        "speaker": s.speaker,
                        "duration_ms": s.duration_ms,
                        "share_ratio": s.share_ratio,
                        "turn_count": s.turn_count,
                    }
                    for s in doc.speaker_shares
                ],
                "chapters": [
                    {
                        "index": ch.index,
                        "title": ch.title,
                        "start_ms": ch.start_ms,
                        "end_ms": ch.end_ms,
                    }
                    for ch in doc.chapters
                ],
                "decisions": [
                    {"id": d.id, "summary": d.summary, "timestamp_ms": d.timestamp_ms}
                    for d in doc.decisions
                ],
                "action_items": [
                    {
                        "id": a.id,
                        "bookmark_id": a.bookmark_id,
                        "text": a.text,
                        "assignee_label": a.assignee_label,
                        "checked": a.checked,
                        "timestamp_ms": a.timestamp_ms,
                    }
                    for a in doc.action_items
                ],
                "risks": [
                    {"id": r.id, "summary": r.summary, "timestamp_ms": r.timestamp_ms}
                    for r in doc.risks
                ],
                "verbatim_quotes": [
                    {
                        "id": q.id,
                        "speaker": q.speaker,
                        "text": q.text,
                        "start_ms": q.start_ms,
                        "end_ms": q.end_ms,
                    }
                    for q in doc.verbatim_quotes
                ],
            },
        ),
    )


def _grounded_turn_payload(record: GroundedAssistantTurnRecord) -> Any:
    return parse(
        "GroundedAssistantTurn",
        cast(
            Any,
            {
                "object": "nexus.grounded_assistant_turn",
                "turn": assistant_turn_payload(record.turn),
                "knowledge_scopes": list(record.knowledge_scopes),
                "citations": [
                    {
                        "source_kind": c.source_kind,
                        "resource_id": c.resource_id,
                        "title": c.title,
                        "snippet": c.snippet,
                        "timestamp_ms": c.timestamp_ms,
                    }
                    for c in record.citations
                ],
            },
        ),
    )


def _annotation_from_body(body: dict[str, Any]) -> DubbingSegmentAnnotation:
    return DubbingSegmentAnnotation(
        speaking_rate=float(body.get("speaking_rate", 1.0)),
        prosody_stability=float(body.get("prosody_stability", 0.75)),
        pause_after_ms=int(body.get("pause_after_ms", 300)),
        phoneme_overrides=tuple(
            PhonemeOverride(span=item["span"], pinyin=item["pinyin"])
            for item in body.get("phoneme_overrides", ())
        ),
        emphasis_spans=tuple(
            EmphasisSpan(start=int(item["start"]), end=int(item["end"]), level=item["level"])
            for item in body.get("emphasis_spans", ())
        ),
    )


def create_studio_router(
    studio: WorkbenchStudio | None,
    *,
    default_workspace_id: str,
    cursor: CursorCodec,
    max_json_bytes: int,
    body_timeout_seconds: float,
) -> APIRouter:
    validate_limits(max_json_bytes, body_timeout_seconds)
    document = contract()
    defaults = {
        op["operationId"]: default_limit(document, op)
        for item in document["paths"].values()
        for op in item.values()
        if op["operationId"] in {"listDubbingScripts", "listProjectMeetings"}
    }
    router = APIRouter()

    async def dispatch(operation: str, value: dict[str, Any]) -> tuple[int, Any]:
        if studio is None:
            raise IngressError("workbench_unavailable")
        path = value["path"]
        query = value["query"]
        headers = value["headers"]
        body = value.get("body") or {}
        key = headers.get("idempotency-key")

        if operation == "getWorkbenchOverview":
            workspace = query.get("workspace_id", default_workspace_id)
            snapshot, voice_status, featured = await studio.get_overview(workspace_id=workspace)
            return 200, parse(
                "WorkbenchOverview",
                cast(
                    Any,
                    {
                        "object": "nexus.workbench_overview",
                        "workspace_id": snapshot.workspace_id,
                        "generated_at": _ts(snapshot.generated_at),
                        "counts": {
                            "active_projects": snapshot.counts.active_projects,
                            "transcripts": snapshot.counts.transcripts,
                            "dubbing_scripts": snapshot.counts.dubbing_scripts,
                            "sealed_meetings": snapshot.counts.sealed_meetings,
                        },
                        "recent_items": [
                            {
                                "id": item.id,
                                "kind": item.kind,
                                "project_id": item.project_id,
                                "project_name": item.project_name,
                                "title": item.title,
                                "status": item.status,
                                "updated_at": _ts(item.updated_at),
                            }
                            for item in snapshot.recent_items
                        ],
                        "weekly_trend": [
                            {
                                "date": bucket.date,
                                "transcripts_count": bucket.transcripts_count,
                                "dubbing_segments_count": bucket.dubbing_segments_count,
                                "meetings_count": bucket.meetings_count,
                            }
                            for bucket in snapshot.weekly_trend
                        ],
                        "voice_catalogue_status": voice_status,
                        "featured_voices": featured,
                    },
                ),
            )

        if operation == "listDubbingScripts":
            project_id = path["project_id"]
            after = (
                cursor.decode(query["cursor"], kind="dubbing_scripts", parent_id=project_id)
                if "cursor" in query
                else None
            )
            page = await studio.list_dubbing_scripts(
                workspace_id=default_workspace_id,
                project_id=project_id,
                limit=int(query.get("limit", defaults[operation])),
                after=after,
            )
            next_tok = None if page.next_position is None else cursor.encode(page.next_position)
            return 200, parse(
                "DubbingScriptList",
                cast(
                    Any,
                    {
                        "object": "nexus.list",
                        "data": [_script_payload(item) for item in page.items],
                        "has_more": next_tok is not None,
                        "next_cursor": next_tok,
                    },
                ),
            )

        if operation == "createDubbingScript":
            seeds = tuple(
                DubbingSegmentSeedInput(
                    text=seg["text"],
                    voice_id=None if "voice" not in seg else seg["voice"]["id"],
                    voice_revision=None if "voice" not in seg else int(seg["voice"]["revision"]),
                    annotation=_annotation_from_body(seg),
                )
                for seg in body.get("initial_segments", ())
            )
            detail = await studio.create_dubbing_script(
                workspace_id=default_workspace_id,
                project_id=path["project_id"],
                title=body["title"],
                default_voice_id=body["default_voice"]["id"],
                default_voice_revision=int(body["default_voice"]["revision"]),
                default_model=body["default_model"],
                model_binding_id=body["model_binding"]["id"],
                model_binding_revision=int(body["model_binding"]["revision"]),
                initial_segments=seeds,
                key=key,
            )
            return 201, _detail_payload(detail)

        if operation == "getDubbingScript":
            return 200, _detail_payload(
                await studio.get_dubbing_script(
                    workspace_id=default_workspace_id, script_id=path["script_id"]
                )
            )

        if operation == "createDubbingSegment":
            seg = await studio.create_dubbing_segment(
                workspace_id=default_workspace_id,
                script_id=path["script_id"],
                ordinal=int(body["ordinal"]),
                text=body["text"],
                voice_id=body["voice"]["id"],
                voice_revision=int(body["voice"]["revision"]),
                model=body["model"],
                model_binding_id=body["model_binding"]["id"],
                model_binding_revision=int(body["model_binding"]["revision"]),
                annotation=_annotation_from_body(body),
                key=key,
            )
            return 201, parse("DubbingSegment", cast(Any, _segment_payload(seg)))

        if operation == "updateDubbingSegment":
            voice = body.get("voice")
            phonemes = (
                None
                if "phoneme_overrides" not in body
                else tuple(
                    PhonemeOverride(span=item["span"], pinyin=item["pinyin"])
                    for item in body["phoneme_overrides"]
                )
            )
            emph = (
                None
                if "emphasis_spans" not in body
                else tuple(
                    EmphasisSpan(
                        start=int(item["start"]), end=int(item["end"]), level=item["level"]
                    )
                    for item in body["emphasis_spans"]
                )
            )
            seg = await studio.update_dubbing_segment(
                workspace_id=default_workspace_id,
                segment_id=path["segment_id"],
                expected_revision=int(body["expected_revision"]),
                text=body.get("text"),
                voice_id=None if voice is None else voice["id"],
                voice_revision=None if voice is None else int(voice["revision"]),
                speaking_rate=None if "speaking_rate" not in body else float(body["speaking_rate"]),
                prosody_stability=None
                if "prosody_stability" not in body
                else float(body["prosody_stability"]),
                pause_after_ms=None
                if "pause_after_ms" not in body
                else int(body["pause_after_ms"]),
                phoneme_overrides=phonemes,
                emphasis_spans=emph,
                key=key,
            )
            return 200, parse("DubbingSegment", cast(Any, _segment_payload(seg)))

        if operation == "createDubbingSegmentTake":
            take = await studio.create_dubbing_segment_take(
                workspace_id=default_workspace_id,
                segment_id=path["segment_id"],
                expected_revision=int(body["expected_revision"]),
                key=key,
            )
            return 202, _take_payload(take)

        if operation == "createDubbingExport":
            job = await studio.create_dubbing_export(
                workspace_id=default_workspace_id,
                script_id=path["script_id"],
                export_format=body["format"],
                expected_revision=int(body["expected_revision"]),
                segment_ids=body.get("segment_ids"),
                key=key,
            )
            return 202, export_job_payload(job)

        if operation == "exportDubbingScriptSrt":
            return 200, _srt_payload(
                await studio.export_dubbing_srt(
                    workspace_id=default_workspace_id, script_id=path["script_id"]
                )
            )

        if operation == "listProjectMeetings":
            project_id = path["project_id"]
            after = (
                cursor.decode(query["cursor"], kind="meetings", parent_id=project_id)
                if "cursor" in query
                else None
            )
            meetings_page = await studio.list_project_meetings(
                workspace_id=default_workspace_id,
                project_id=project_id,
                limit=int(query.get("limit", defaults[operation])),
                after=after,
            )
            next_tok = (
                None
                if meetings_page.next_position is None
                else cursor.encode(meetings_page.next_position)
            )
            return 200, parse(
                "MeetingList",
                cast(
                    Any,
                    {
                        "object": "nexus.list",
                        "data": [meeting_payload(item) for item in meetings_page.items],
                        "has_more": next_tok is not None,
                        "next_cursor": next_tok,
                    },
                ),
            )

        if operation == "listMeetingBookmarks":
            items = await studio.list_meeting_bookmarks(
                workspace_id=default_workspace_id, meeting_id=path["meeting_id"]
            )
            return 200, parse(
                "MeetingBookmarkList",
                cast(
                    Any,
                    {
                        "object": "nexus.list",
                        "data": [_bookmark_payload(item) for item in items],
                        "has_more": False,
                        "next_cursor": None,
                    },
                ),
            )

        if operation == "createMeetingBookmark":
            item = await studio.create_meeting_bookmark(
                workspace_id=default_workspace_id,
                meeting_id=path["meeting_id"],
                kind=body["kind"],
                timestamp_ms=int(body["timestamp_ms"]),
                note=body["note"],
                utterance_id=body.get("utterance_id"),
                speaker_label=body.get("speaker_label"),
                assignee_label=body.get("assignee_label"),
                key=key,
            )
            return 201, _bookmark_payload(item)

        if operation == "updateMeetingBookmark":
            item = await studio.update_meeting_bookmark(
                workspace_id=default_workspace_id,
                meeting_id=path["meeting_id"],
                bookmark_id=path["bookmark_id"],
                checked=body.get("checked"),
                note=body.get("note"),
                assignee_label_set="assignee_label" in body,
                assignee_label=body.get("assignee_label"),
            )
            return 200, _bookmark_payload(item)

        if operation == "getMeetingStructuredMinutes":
            return 200, _structured_minutes_payload(
                await studio.get_structured_minutes(
                    workspace_id=default_workspace_id, meeting_id=path["meeting_id"]
                )
            )

        if operation == "createGroundedAssistantTurn":
            voice = body["voice"]
            profile = body.get("profile")
            record = await studio.create_grounded_assistant_turn(
                workspace_id=default_workspace_id,
                project_id=path["project_id"],
                input_text=body["input_text"],
                voice_id=voice["id"],
                voice_revision=int(voice["revision"]),
                knowledge_scopes=tuple(body.get("knowledge_scopes", ())),
                model=body.get("model"),
                profile_id=None if profile is None else profile["id"],
                profile_revision=None if profile is None else int(profile["revision"]),
                key=key,
            )
            return 202, _grounded_turn_payload(record)

        if operation == "getGroundedAssistantTurn":
            return 200, _grounded_turn_payload(
                await studio.get_grounded_assistant_turn(
                    workspace_id=default_workspace_id, turn_id=path["turn_id"]
                )
            )

        if operation == "handoffAssistantTurnToDubbing":
            detail = await studio.handoff_assistant_turn_to_dubbing(
                workspace_id=default_workspace_id,
                turn_id=path["turn_id"],
                title=body.get("title"),
                default_model=body["default_model"],
                model_binding_id=body["model_binding"]["id"],
                model_binding_revision=int(body["model_binding"]["revision"]),
                key=key,
            )
            return 201, _detail_payload(detail)

        raise IngressError("invalid_request")

    def endpoint(operation: str, has_body: bool) -> Callable[[Request], Awaitable[Response]]:
        async def handle(request: Request) -> Response:
            rid = request_id(request)
            try:
                value = await read_envelope(
                    request,
                    operation,
                    has_body=has_body,
                    max_json_bytes=max_json_bytes,
                    body_timeout_seconds=body_timeout_seconds,
                )
                status, payload = await dispatch(operation, value)
                headers = {"X-Request-ID": rid, "Cache-Control": "no-store"}
                validate_response(operation, status, {"body": payload, "headers": headers})
                return JSONResponse(payload, status_code=status, headers=headers)
            except IngressError as error:
                return _error(error.code, rid, operation)
            except InvalidCursorError:
                return _error("invalid_cursor", rid, operation)
            except LlmError as error:
                return _error(LLM_CODES.get(error.code, "llm_unavailable"), rid, operation)
            except ResourceNotFoundError:
                return _error("resource_not_found", rid, operation)
            except IdempotencyConflictError:
                return _error("idempotency_conflict", rid, operation)
            except RevisionConflictError:
                return _error("revision_conflict", rid, operation)
            except AssistantStateConflictError, InvalidVersionChangeError:
                return _error("invalid_change", rid, operation)
            except RuntimeError as error:
                if str(error) == "workbench_unavailable":
                    return _error("workbench_unavailable", rid, operation)
                return _unexpected_error(error, rid, operation)
            except VersionStoreError as error:
                return _error(
                    "outcome_unknown" if error.commit_unknown else "store_unavailable",
                    rid,
                    operation,
                )
            except Exception as error:
                return _unexpected_error(error, rid, operation)

        return handle

    for path_key, item in document["paths"].items():
        for method, op in item.items():
            name = op["operationId"]
            if name in OPERATIONS:
                router.add_api_route(
                    path_key,
                    endpoint(name, "requestBody" in op),
                    methods=[method.upper()],
                    operation_id=name,
                    response_model=None,
                )
    return router
