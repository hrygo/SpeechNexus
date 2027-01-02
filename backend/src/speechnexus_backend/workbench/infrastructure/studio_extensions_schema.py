"""Owner-only workbench studio extensions fragment (schema revision 14).

All five child tables cascade via ON DELETE CASCADE from existing parent tables
(render_units, meetings, projects, assistant_turns, books) so project deletion
erases them atomically without expanding the deletion-cleanup table surface.
"""

from __future__ import annotations

from speechnexus_backend.workbench.infrastructure.version_schema import schema_identifier
from speechnexus_portable_sql.vendor import sql

STUDIO_TABLES = frozenset(
    {
        "dubbing_segment_annotations",
        "meeting_bookmarks",
        "meeting_bookmark_receipts",
        "assistant_turn_contexts",
        "assistant_handoff_receipts",
    }
)

DUBBING_ANNOTATION_UPDATABLE_COLUMNS = frozenset(
    {
        "emphasis_spans_json",
        "pause_after_ms",
        "phoneme_overrides_json",
        "prosody_stability",
        "speaking_rate",
        "updated_at",
    }
)

MEETING_BOOKMARK_UPDATABLE_COLUMNS = frozenset(
    {
        "assignee_label",
        "checked",
        "note",
        "updated_at",
    }
)


def studio_extensions_migration_sql(schema: str) -> sql.Composed:
    """Strict fresh-schema DDL executed by bootstrap_sql."""
    return sql.SQL(_DDL).format(s=schema_identifier(schema))


def studio_extensions_upgrade_v13_sql(schema: str) -> sql.Composed:
    """Idempotent controlled upgrade DDL from revision 13 to 14."""
    return sql.SQL(_UPGRADE_V13_DDL).format(s=schema_identifier(schema))


def grant_studio_extensions_runtime_sql(schema: str, role: str) -> sql.Composed:
    ann_cols = sql.SQL(", ").join(
        sql.Identifier(name) for name in sorted(DUBBING_ANNOTATION_UPDATABLE_COLUMNS)
    )
    bmk_cols = sql.SQL(", ").join(
        sql.Identifier(name) for name in sorted(MEETING_BOOKMARK_UPDATABLE_COLUMNS)
    )
    return sql.SQL("""
    GRANT SELECT, INSERT ON {s}.dubbing_segment_annotations, {s}.meeting_bookmarks,
        {s}.meeting_bookmark_receipts, {s}.assistant_turn_contexts,
        {s}.assistant_handoff_receipts TO {r};
    GRANT UPDATE ({ann_cols}) ON {s}.dubbing_segment_annotations TO {r};
    GRANT UPDATE ({bmk_cols}) ON {s}.meeting_bookmarks TO {r};
    """).format(
        s=schema_identifier(schema),
        r=sql.Identifier(role),
        ann_cols=ann_cols,
        bmk_cols=bmk_cols,
    )


def grant_studio_extensions_cleanup_sql(schema: str, role: str) -> sql.Composed:
    return sql.SQL(
        "GRANT SELECT ON {s}.dubbing_segment_annotations, {s}.meeting_bookmarks, "
        "{s}.meeting_bookmark_receipts, {s}.assistant_turn_contexts, "
        "{s}.assistant_handoff_receipts TO {r}"
    ).format(s=schema_identifier(schema), r=sql.Identifier(role))


_DDL = """
CREATE TABLE {s}.dubbing_segment_annotations (
    unit_id text PRIMARY KEY REFERENCES {s}.render_units(id) ON DELETE CASCADE,
    speaking_rate double precision NOT NULL DEFAULT 1.0
        CHECK (speaking_rate BETWEEN 0.5 AND 2.0),
    prosody_stability double precision NOT NULL DEFAULT 0.75
        CHECK (prosody_stability BETWEEN 0.0 AND 1.0),
    pause_after_ms integer NOT NULL DEFAULT 300
        CHECK (pause_after_ms BETWEEN 0 AND 5000),
    phoneme_overrides_json text NOT NULL DEFAULT '[]'
        CHECK (char_length(phoneme_overrides_json) BETWEEN 2 AND 16000),
    emphasis_spans_json text NOT NULL DEFAULT '[]'
        CHECK (char_length(emphasis_spans_json) BETWEEN 2 AND 16000),
    updated_at timestamptz NOT NULL
);
CREATE TABLE {s}.meeting_bookmarks (
    id text PRIMARY KEY CHECK (char_length(id) BETWEEN 1 AND 128),
    meeting_id text NOT NULL REFERENCES {s}.meetings(id) ON DELETE CASCADE,
    project_id text NOT NULL REFERENCES {s}.projects(id) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('highlight', 'action_item', 'decision', 'risk')),
    timestamp_ms bigint NOT NULL CHECK (timestamp_ms BETWEEN 0 AND 86400000),
    utterance_id text CHECK (utterance_id IS NULL OR char_length(utterance_id) BETWEEN 1 AND 128),
    speaker_label text CHECK (
        speaker_label IS NULL OR char_length(speaker_label) BETWEEN 1 AND 128
    ),
    assignee_label text CHECK (
        assignee_label IS NULL OR char_length(assignee_label) BETWEEN 1 AND 128
    ),
    note text NOT NULL CHECK (char_length(note) BETWEEN 1 AND 2000),
    checked boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL CHECK (updated_at >= created_at),
    UNIQUE (meeting_id, id)
);
CREATE INDEX meeting_bookmarks_meeting_idx
    ON {s}.meeting_bookmarks (meeting_id, timestamp_ms, id);
CREATE TABLE {s}.meeting_bookmark_receipts (
    scope_id text NOT NULL,
    key_digest text NOT NULL CHECK (key_digest ~ '^[0-9a-f]{{64}}$'),
    intent_digest text NOT NULL CHECK (intent_digest ~ '^[0-9a-f]{{64}}$'),
    bookmark_id text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (scope_id, key_digest),
    FOREIGN KEY (scope_id, bookmark_id)
        REFERENCES {s}.meeting_bookmarks (meeting_id, id) ON DELETE CASCADE
);
CREATE TABLE {s}.assistant_turn_contexts (
    turn_id text PRIMARY KEY REFERENCES {s}.assistant_turns(id) ON DELETE CASCADE,
    knowledge_scopes_json text NOT NULL DEFAULT '[]'
        CHECK (char_length(knowledge_scopes_json) BETWEEN 2 AND 1024),
    citations_json text NOT NULL DEFAULT '[]'
        CHECK (char_length(citations_json) BETWEEN 2 AND 32000),
    created_at timestamptz NOT NULL
);
CREATE TABLE {s}.assistant_handoff_receipts (
    scope_id text NOT NULL REFERENCES {s}.assistant_turns(id) ON DELETE CASCADE,
    key_digest text NOT NULL CHECK (key_digest ~ '^[0-9a-f]{{64}}$'),
    intent_digest text NOT NULL CHECK (intent_digest ~ '^[0-9a-f]{{64}}$'),
    script_id text NOT NULL REFERENCES {s}.books(id) ON DELETE CASCADE,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (scope_id, key_digest)
);
"""

_UPGRADE_V13_DDL = _DDL.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ").replace(
    "CREATE INDEX ", "CREATE INDEX IF NOT EXISTS "
)
