"""Single-row leader election table and authoritative time-probe anchor for reconciler (WS-4 S2.4).

``reconciler_leases`` is the Level 0 coordination lock in the global lock hierarchy:
``Level 0: reconciler_leases`` (only touched by ``speechnexus-reconciler``) ->
``Level 1: coordination_keyed_locks`` (ascending ``bucket_no``) ->
``Level 2: business lease / readiness / cancellation rows``.

``schema_meta`` is the canonical ADR 0016 §7.1 single-row ``FROM`` anchor
(``migrations/0002_portable_contract.sql`` / ``0005_portable_usage_intervals.sql``).
Ensuring its presence in the Alembic-managed ``speech`` schema and granting
``SELECT`` on ``schema_meta`` to ``sn_reconciler_lease`` enables the dedicated
pre-checked-out time-probe connection to verify
``(CURRENT_TIMESTAMP, schema_rev, schema_fingerprint, authority_epoch)`` after all
lock-waiting DML and before ``COMMIT``.
"""

from __future__ import annotations

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name

RECONCILER_LEASE_TABLE = "reconciler_leases"
RECONCILER_LEADER_LEASE_KEY = "reconciler_leader"

SCHEMA_META_TABLE = "schema_meta"
SCHEMA_META_PORTABLE_ID = "portable"
SCHEMA_META_CANONICAL_REV = "0005"
SCHEMA_META_CANONICAL_FINGERPRINT = (
    "d99bfdf39af69477376fbe5ef2f96ac752a82f2b03a3fe4c745e2e961fda4ed6"
)

RECONCILER_LEASE_COLUMN_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("lease_key", 'VARCHAR(64) COLLATE "C" NOT NULL'),
    ("owner_id", 'VARCHAR(128) COLLATE "C" NOT NULL'),
    ("lease_until", "TIMESTAMPTZ NOT NULL"),
    ("fencing_token", "BIGINT NOT NULL"),
    ("version", "BIGINT NOT NULL DEFAULT 1"),
)

RECONCILER_LEASE_COLUMNS: tuple[str, ...] = tuple(
    name for name, _ in RECONCILER_LEASE_COLUMN_DEFINITIONS
)
RECONCILER_LEASE_INSERT_COLUMNS: tuple[str, ...] = RECONCILER_LEASE_COLUMNS
RECONCILER_LEASE_UPDATE_COLUMNS: tuple[str, ...] = (
    "owner_id",
    "lease_until",
    "fencing_token",
    "version",
)

RECONCILER_LEASE_DDL: tuple[str, ...] = (
    f"CREATE TABLE IF NOT EXISTS {SCHEMA_META_TABLE} (\n"
    "    meta_id VARCHAR(32) NOT NULL,\n"
    "    schema_rev VARCHAR(64) NOT NULL,\n"
    "    schema_fingerprint CHAR(64) NOT NULL,\n"
    "    authority_epoch DECIMAL(38,0) NOT NULL,\n"
    "    PRIMARY KEY (meta_id)\n"
    ")",
    f"CREATE TABLE IF NOT EXISTS {RECONCILER_LEASE_TABLE} (\n    "
    + ",\n    ".join(
        f"{name} {definition}" for name, definition in RECONCILER_LEASE_COLUMN_DEFINITIONS
    )
    + ",\n    PRIMARY KEY (lease_key)"
    + ",\n    CHECK (length(lease_key) BETWEEN 1 AND 64)"
    + ",\n    CHECK (length(owner_id) BETWEEN 1 AND 128)"
    + ",\n    CHECK (fencing_token >= 1)"
    + ",\n    CHECK (version >= 1)"
    + "\n)",
)


def reconciler_lease_grants(schema: str, role: str) -> tuple[str, ...]:
    """Column-scoped privileges for ``sn_reconciler_lease`` (member of ``sn_reconciler_mux``)."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f'GRANT SELECT ON "{schema}".{SCHEMA_META_TABLE} TO "{role}"',
        f'GRANT SELECT ON "{schema}".{RECONCILER_LEASE_TABLE} TO "{role}"',
        f"GRANT INSERT ({', '.join(RECONCILER_LEASE_INSERT_COLUMNS)}) "
        f'ON "{schema}".{RECONCILER_LEASE_TABLE} TO "{role}"',
        f"GRANT UPDATE ({', '.join(RECONCILER_LEASE_UPDATE_COLUMNS)}) "
        f'ON "{schema}".{RECONCILER_LEASE_TABLE} TO "{role}"',
    )


__all__ = [
    "RECONCILER_LEADER_LEASE_KEY",
    "RECONCILER_LEASE_COLUMNS",
    "RECONCILER_LEASE_COLUMN_DEFINITIONS",
    "RECONCILER_LEASE_DDL",
    "RECONCILER_LEASE_INSERT_COLUMNS",
    "RECONCILER_LEASE_TABLE",
    "RECONCILER_LEASE_UPDATE_COLUMNS",
    "SCHEMA_META_CANONICAL_FINGERPRINT",
    "SCHEMA_META_CANONICAL_REV",
    "SCHEMA_META_PORTABLE_ID",
    "SCHEMA_META_TABLE",
    "reconciler_lease_grants",
]
