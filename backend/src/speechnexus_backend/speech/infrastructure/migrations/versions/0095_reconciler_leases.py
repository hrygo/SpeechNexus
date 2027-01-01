"""Create ``reconciler_leases`` and ensure ``schema_meta`` time-probe anchor exists (WS-4 S2.4).

``reconciler_leases`` provides single-row leader election and Level 0 ``FOR UPDATE``
fencing for the 2-replica ``speechnexus-reconciler`` daemon. ``schema_meta`` provides
the canonical ADR 0016 §7.1 single-row ``FROM`` anchor so the dedicated pre-checked-out
probe connection can verify ``(CURRENT_TIMESTAMP, schema_rev, schema_fingerprint,
authority_epoch)`` after all lock-waiting DML and before ``COMMIT``.

Seeding ``schema_meta`` uses the portable read-before-insert pattern (preserving any
existing ``authority_epoch`` when ``schema_meta`` was already bootstrapped).
``downgrade`` drops ``reconciler_leases`` and leaves ``schema_meta`` intact.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import Connection, text

from speechnexus_backend.speech.infrastructure.reconciler_lease_schema import (
    RECONCILER_LEASE_DDL,
    RECONCILER_LEASE_TABLE,
    SCHEMA_META_CANONICAL_FINGERPRINT,
    SCHEMA_META_CANONICAL_REV,
    SCHEMA_META_PORTABLE_ID,
    SCHEMA_META_TABLE,
)

revision = "0095_reconciler_leases"
down_revision = "0094_retire_delivered_at_us"
branch_labels = None
depends_on = None

_SELECT_META_SQL = f"SELECT meta_id FROM {SCHEMA_META_TABLE} WHERE meta_id = :meta_id"
_INSERT_META_SQL = (
    f"INSERT INTO {SCHEMA_META_TABLE} "
    "(meta_id, schema_rev, schema_fingerprint, authority_epoch) "
    "VALUES (:meta_id, :schema_rev, :schema_fingerprint, :authority_epoch)"
)


def _seed_schema_meta_if_absent(connection: Connection) -> None:
    existing = connection.execute(
        text(_SELECT_META_SQL),
        {"meta_id": SCHEMA_META_PORTABLE_ID},
    ).scalar_one_or_none()
    if existing is not None:
        return
    connection.execute(
        text(_INSERT_META_SQL),
        {
            "meta_id": SCHEMA_META_PORTABLE_ID,
            "schema_rev": SCHEMA_META_CANONICAL_REV,
            "schema_fingerprint": SCHEMA_META_CANONICAL_FINGERPRINT,
            "authority_epoch": 1,
        },
    )


def upgrade() -> None:
    for statement in RECONCILER_LEASE_DDL:
        op.execute(statement)
    _seed_schema_meta_if_absent(op.get_bind())


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {RECONCILER_LEASE_TABLE}")
