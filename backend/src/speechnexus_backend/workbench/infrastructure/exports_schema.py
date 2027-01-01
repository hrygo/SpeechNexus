"""Owner-only export-job fragment, after the book whose manifest it pins.

An export names the casting revision it was accepted against, so a later casting
change can never silently alter what a running or finished export produced.
"""

from __future__ import annotations

import hashlib

from speechnexus_backend.workbench.infrastructure.version_schema import schema_identifier
from speechnexus_portable_sql.vendor import sql

EXPORT_LOCK_BUCKETS = 65_536
EXPORT_MAX_ATTEMPTS = 3
EXPORT_LEASE_TTL_SECONDS = 300
EXPORT_HEARTBEAT_INTERVAL_SECONDS = 60

# The exact mutable column set, shared by the grant below and the startup check.
UPDATABLE_COLUMNS = frozenset(
    {
        "artifact",
        "attempt_no",
        "claim_owner_id",
        "claim_until",
        "claim_version",
        "error",
        "progress_completed",
        "progress_total",
        "status",
        "updated_at",
    }
)


def export_bucket_no(export_id: str) -> int:
    """Deterministic bucket in [0, 65535] from the first 8 bytes of SHA-256(id)."""
    digest = hashlib.sha256(export_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % EXPORT_LOCK_BUCKETS


def exports_migration_sql(schema: str) -> sql.Composed:
    return sql.SQL(_DDL).format(s=schema_identifier(schema))


def exports_upgrade_v12_add_columns_sql(schema: str) -> sql.Composed:
    return sql.SQL(_UPGRADE_V12_ADD_COLUMNS_DDL).format(s=schema_identifier(schema))


def exports_upgrade_v12_finalize_sql(schema: str) -> sql.Composed:
    return sql.SQL(_UPGRADE_V12_FINALIZE_DDL).format(s=schema_identifier(schema))


def grant_exports_runtime_sql(schema: str, role: str) -> sql.Composed:
    columns = sql.SQL(", ").join(sql.Identifier(name) for name in sorted(UPDATABLE_COLUMNS))
    return sql.SQL("""
    GRANT SELECT, INSERT ON {s}.export_jobs, {s}.export_job_receipts TO {r};
    GRANT UPDATE ({columns}) ON {s}.export_jobs TO {r};
    """).format(s=schema_identifier(schema), r=sql.Identifier(role), columns=columns)


_DDL = """
CREATE TABLE {s}.export_jobs (
    id text PRIMARY KEY CHECK (char_length(id) BETWEEN 1 AND 128),
    project_id text NOT NULL REFERENCES {s}.projects(id) ON DELETE CASCADE,
    book_id text NOT NULL REFERENCES {s}.books(id) ON DELETE CASCADE,
    bucket_no integer NOT NULL CHECK (bucket_no BETWEEN 0 AND 65535),
    status text NOT NULL CHECK (status IN
        ('queued','running','cancelling','succeeded','failed','cancelled','expired')),
    export_format text NOT NULL CHECK (export_format IN ('wav','mp3','zip')),
    manifest_revision numeric(19,0) NOT NULL
        CHECK (manifest_revision BETWEEN 1 AND 9999999999999999999),
    progress_completed integer NOT NULL CHECK (progress_completed >= 0),
    progress_total integer NOT NULL CHECK (progress_total >= 1),
    claim_owner_id text CHECK (
        claim_owner_id IS NULL OR char_length(claim_owner_id) BETWEEN 1 AND 128
    ),
    claim_version bigint NOT NULL DEFAULT 0 CHECK (claim_version >= 0),
    claim_until timestamptz,
    attempt_no integer NOT NULL DEFAULT 0 CHECK (attempt_no >= 0),
    unit_ids jsonb CHECK (unit_ids IS NULL OR (jsonb_typeof(unit_ids) = 'array'
        AND jsonb_array_length(unit_ids) >= 1 AND octet_length(CAST(unit_ids AS text)) <= 20000)),
    artifact jsonb CHECK (artifact IS NULL OR (jsonb_typeof(artifact) = 'object'
        AND octet_length(CAST(artifact AS text)) <= 4000)),
    error jsonb CHECK (error IS NULL OR (jsonb_typeof(error) = 'object'
        AND octet_length(CAST(error AS text)) <= 4000)),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL CHECK (updated_at >= created_at),
    UNIQUE (project_id, id),
    CHECK (progress_completed <= progress_total),
    CHECK ((status = 'failed') = (error IS NOT NULL)),
    CHECK ((status = 'succeeded') = (artifact IS NOT NULL))
);
CREATE INDEX export_jobs_dispatch_idx
    ON {s}.export_jobs (status, claim_until, created_at, id);
CREATE TABLE {s}.export_job_receipts (
    scope_id text NOT NULL,
    key_digest text NOT NULL CHECK (key_digest ~ '^[0-9a-f]{{64}}$'),
    intent_digest text NOT NULL CHECK (intent_digest ~ '^[0-9a-f]{{64}}$'),
    export_id text NOT NULL,
    created_at timestamptz NOT NULL,
    PRIMARY KEY (scope_id, key_digest),
    FOREIGN KEY (scope_id, export_id)
        REFERENCES {s}.export_jobs(project_id, id) ON DELETE CASCADE
);
"""

_UPGRADE_V12_ADD_COLUMNS_DDL = """
ALTER TABLE {s}.export_jobs
    ADD COLUMN IF NOT EXISTS bucket_no integer,
    ADD COLUMN IF NOT EXISTS claim_owner_id text
        CHECK (claim_owner_id IS NULL OR char_length(claim_owner_id) BETWEEN 1 AND 128),
    ADD COLUMN IF NOT EXISTS claim_version bigint NOT NULL DEFAULT 0
        CHECK (claim_version >= 0),
    ADD COLUMN IF NOT EXISTS claim_until timestamptz,
    ADD COLUMN IF NOT EXISTS attempt_no integer NOT NULL DEFAULT 0
        CHECK (attempt_no >= 0);
"""

_UPGRADE_V12_FINALIZE_DDL = """
ALTER TABLE {s}.export_jobs
    ALTER COLUMN bucket_no SET NOT NULL,
    ADD CONSTRAINT export_jobs_bucket_no_bounds CHECK (bucket_no BETWEEN 0 AND 65535);
CREATE INDEX IF NOT EXISTS export_jobs_dispatch_idx
    ON {s}.export_jobs (status, claim_until, created_at, id);
"""
