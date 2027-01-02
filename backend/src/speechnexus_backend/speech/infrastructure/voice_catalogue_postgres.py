"""Bounded reads of immutable published voice facts, never approval originals."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any

from speechnexus_contracts.voice_catalogue_http import validate_response

from speechnexus_backend.speech.domain.publications import PublicationUnavailableError
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.publications_sql import PublicationCursor
from speechnexus_backend.speech.infrastructure.voice_catalogue_schema import VOICE_READER_VIEW


def _document(row: dict[str, Any]) -> dict[str, Any]:
    if row["document"] is None:
        raise PublicationUnavailableError
    body: dict[str, Any] = deepcopy(row["document"])
    validate_response("getVoiceRevision", 200, {"body": body})
    if (body["voice_id"], body["revision"], body["status"]) != (
        row["voice_id"],
        row["revision"],
        "published",
    ):
        raise ValueError("Published voice identity mismatch")
    published = datetime.fromisoformat(body["published_at"].replace("Z", "+00:00"))
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    if published != epoch + timedelta(microseconds=row["published_at_us"]):
        raise ValueError("Published voice time mismatch")
    if row["retirement_mode"] is not None:
        body["status"] = "disabled" if row["retirement_mode"] == "disable" else "retired"
        body["retired_at"] = (
            (epoch + timedelta(microseconds=row["retired_at_us"]))
            .isoformat()
            .replace("+00:00", "Z")
        )
        body["disabled_reason"] = row["retirement_reason"] if body["status"] == "disabled" else None
    validate_response("getVoiceRevision", 200, {"body": body})
    return body


def _require_publications(cursor: PublicationCursor) -> None:
    # 「视图里有没有任何一行」用标准 `EXISTS` 表达:方言没有 `LIMIT`,
    # 而这里也不是取一页,只是存在性判定。
    cursor.execute(f"SELECT EXISTS (SELECT 1 FROM {VOICE_READER_VIEW}) AS present")
    rows = cursor.fetchall()
    if len(rows) != 1 or not rows[0]["present"]:
        raise PublicationUnavailableError


class PostgresVoiceCatalogue:
    def __init__(self, pool: SpeechPool, *, timeout_seconds: float = 3) -> None:
        self._driver = PostgresPublications(pool, timeout_seconds=timeout_seconds)

    def list_voices(
        self, *, language: str | None, limit: int, cursor: str | None
    ) -> dict[str, Any]:
        def read(db: PublicationCursor) -> dict[str, Any]:
            _require_publications(db)
            # Check publication integrity before filters or pagination can hide
            # a selected fact whose exact qualification is unavailable.
            db.execute(
                f"SELECT EXISTS (SELECT 1 FROM {VOICE_READER_VIEW} WHERE selected "
                "AND retired_at_us IS NULL AND (document IS NULL "
                "OR document->>'voice_id' IS DISTINCT FROM voice_id "
                "OR document->>'revision' IS DISTINCT FROM revision)) AS stale"
            )
            stale = db.fetchall()
            # 判定必须恰好一行;返回多行说明视图/驱动违约,不能当成「没有」。
            if len(stale) != 1 or stale[0]["stale"]:
                raise PublicationUnavailableError
            db.execute(
                # 这里用的是 JSONB `?` 存在运算符,不是占位符;整条语句保持旧式 `%s`,
                # 直到运算符改成 `@>` 形式再迁。混进 `?` 会让翻译层把运算符当占位符。
                f"SELECT * FROM {VOICE_READER_VIEW} WHERE selected AND retired_at_us IS NULL "
                "AND (CAST(%s AS text) IS NULL OR document->'capabilities'->'languages' ? %s) "
                "AND (CAST(%s AS text) IS NULL OR voice_id > %s) ORDER BY voice_id LIMIT %s",
                (language, language, cursor, cursor, limit + 1),
            )
            rows = db.fetchall()
            documents = [_document(row) for row in rows]
            data = [
                {
                    "id": doc["voice_id"],
                    "revision": doc["revision"],
                    "display_name": doc["display_name"],
                    "source_type": doc["source"]["type"],
                    "status": doc["status"],
                    "languages": doc["capabilities"]["languages"],
                    "audio_formats": doc["capabilities"]["audio_formats"],
                }
                for doc in documents[:limit]
            ]
            more = len(rows) > limit
            return {
                "object": "nexus.list",
                "data": data,
                "has_more": more,
                "next_cursor": data[-1]["id"] if more else None,
            }

        return self._driver._run(read, read_only=True, repeatable_read=True)

    def get_revision(self, voice_id: str, revision: str) -> dict[str, Any] | None:
        def read(db: PublicationCursor) -> dict[str, Any] | None:
            _require_publications(db)
            db.execute(
                f"SELECT * FROM {VOICE_READER_VIEW} WHERE voice_id=? AND revision=?",
                (voice_id, revision),
            )
            rows = db.fetchall()
            return _document(rows[0]) if rows else None

        return self._driver._run(read, read_only=True, repeatable_read=True)

    def list_voice_families_v2(
        self,
        *,
        language: str | None,
        source_type: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        """Group immutable published voice revisions by family with active pointer."""

        def read(db: PublicationCursor) -> dict[str, Any]:
            _require_publications(db)
            if cursor is not None:
                db.execute(
                    "SELECT * FROM speech_published_voice_revisions "
                    "WHERE voice_id > ? ORDER BY voice_id, published_at_us",
                    (cursor,),
                )
            else:
                db.execute(
                    "SELECT * FROM speech_published_voice_revisions "
                    "ORDER BY voice_id, published_at_us"
                )
            rows = db.fetchall()
            grouped: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
            for row in rows:
                doc = _document(row)
                grouped.setdefault(str(row["voice_id"]), []).append((row, doc))

            families: list[dict[str, Any]] = []
            for voice_id in sorted(grouped):
                entries = sorted(
                    grouped[voice_id],
                    key=lambda pair: int(str(pair[0]["revision"])),
                )
                active_entry = next(
                    (
                        pair
                        for pair in entries
                        if bool(pair[0]["selected"]) and pair[0]["retirement_mode"] is None
                    ),
                    None,
                )
                representative_doc = active_entry[1] if active_entry is not None else entries[-1][1]
                family_source_type = str(representative_doc["source"]["type"])
                family_languages = list(representative_doc["capabilities"]["languages"])
                if source_type is not None and family_source_type != source_type:
                    continue
                if language is not None and language not in family_languages:
                    continue
                revisions = [
                    {
                        "revision": str(doc["revision"]),
                        "revision_id": str(row["revision_id"]),
                        "selected": bool(row["selected"]) and row["retirement_mode"] is None,
                        "status": str(doc["status"]),
                        "published_at": str(doc["published_at"]),
                        "retired_at": doc.get("retired_at"),
                    }
                    for row, doc in entries
                ]
                families.append(
                    {
                        "object": "nexus.voice_family",
                        "voice_id": voice_id,
                        "display_name": str(representative_doc["display_name"]),
                        "source_type": family_source_type,
                        "active_revision": (
                            str(active_entry[1]["revision"]) if active_entry is not None else None
                        ),
                        "languages": family_languages,
                        "audio_formats": list(representative_doc["capabilities"]["audio_formats"]),
                        "revisions": revisions,
                    }
                )
                if len(families) > limit:
                    break

            more = len(families) > limit
            page = families[:limit]
            return {
                "object": "nexus.list",
                "data": page,
                "has_more": more,
                "next_cursor": page[-1]["voice_id"] if more and page else None,
            }

        return self._driver._run(read, read_only=True, repeatable_read=True)
