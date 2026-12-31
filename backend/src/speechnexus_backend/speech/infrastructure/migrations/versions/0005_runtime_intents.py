"""Separate recorded intents from observations and support their durable dispatch."""

from alembic import op

from speechnexus_backend.speech.infrastructure.runtime_intent_schema import RUNTIME_INTENT_DDL

revision = "0005_runtime_intents"
down_revision = "0004_asset_storage"
branch_labels = None
depends_on = None

# 冻结 0005 当时建在草案列 ``delivered_at_us`` 上的待投递索引:``delivered_at`` 直到 ``0068``
# 才加入、``0094`` 才删旧索引并重建在 ``delivered_at`` 上;``RUNTIME_INTENT_DDL`` 描述 head
# 形状(同时供 InnoDB 验证夹具建库),历史修订保留当时的索引列以保证从空库重放迁移链一致。
_HISTORICAL_OUTBOX_PENDING_INDEX = (
    "CREATE INDEX idx_outbox_pending_kind "
    "ON coordination_outbox (event_kind, delivered_at_us, event_id)"
)


def upgrade() -> None:
    for statement in (*RUNTIME_INTENT_DDL[:-1], _HISTORICAL_OUTBOX_PENDING_INDEX):
        op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("Destructive runtime intent downgrade requires explicit history recovery")
