"""Create low-cardinality ``telemetry_minute_rollups`` and ``slo_daily_windows`` tables (PR-04).

Adds two bounded aggregation tables in the ``speech`` schema for probe-filtered
observability golden signals, latency quantiles, and 30-day SLO availability
windows. ``downgrade`` drops both tables cleanly.
"""

from __future__ import annotations

from alembic import op

from speechnexus_backend.speech.infrastructure.telemetry_rollup_schema import (
    SLO_DAILY_WINDOWS_TABLE,
    TELEMETRY_MINUTE_ROLLUPS_TABLE,
    TELEMETRY_ROLLUP_DDL,
)

revision = "0096_telemetry_rollups"
down_revision = "0095_reconciler_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in TELEMETRY_ROLLUP_DDL:
        op.execute(statement)


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {SLO_DAILY_WINDOWS_TABLE}")
    op.execute(f"DROP TABLE IF EXISTS {TELEMETRY_MINUTE_ROLLUPS_TABLE}")
