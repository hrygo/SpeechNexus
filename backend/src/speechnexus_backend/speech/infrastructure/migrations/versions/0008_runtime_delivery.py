"""Retain transport progress without treating old outbox rows as never sent."""

from alembic import op

from speechnexus_backend.speech.infrastructure.runtime_delivery_schema import (
    RUNTIME_DELIVERY_DDL,
)

revision = "0008_runtime_delivery"
down_revision = "0007_admission_commands"
branch_labels = None
depends_on = None

# 冻结 0008 当时的草案列判定:canonical ``delivered_at`` 直到 ``0068`` 才加入、``0094`` 才退役
# ``delivered_at_us``;head 上的 ``ADOPT_RUNTIME_DELIVERIES_SQL`` 已切到 ``delivered_at``,
# 历史迁移保留当时的草案谓词以保证从空库或 ``0007`` 升级重放行为不变。
_HISTORICAL_ADOPT_SQL = """INSERT INTO runtime_intent_deliveries
    (event_id, delivery_phase, created_at_us, updated_at_us, last_failure_code)
    SELECT o.event_id, 'unknown', stamp.now_us, stamp.now_us, 'legacy_adoption_required'
    FROM coordination_outbox AS o CROSS JOIN (SELECT ? AS now_us) AS stamp
    WHERE o.event_kind = 'runtime' AND o.delivered_at_us IS NULL"""


def upgrade() -> None:
    for statement in RUNTIME_DELIVERY_DDL:
        op.execute(statement)
    # Adopt all old rows at one stable migration-transaction timestamp.
    # This is metadata, never a dispatch or physical-observation fact.
    clock = "CAST(EXTRACT(EPOCH FROM transaction_timestamp()) * 1000000 AS BIGINT)"
    op.execute(_HISTORICAL_ADOPT_SQL.replace("?", clock))


def downgrade() -> None:
    raise RuntimeError("Destructive runtime delivery downgrade requires explicit history recovery")
