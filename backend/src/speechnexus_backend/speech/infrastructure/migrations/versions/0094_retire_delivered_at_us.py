"""退役草案 epoch 列 ``coordination_outbox.delivered_at_us``(#1224,单向)。

``0068_canonical_event_tables`` 已为 ``coordination_outbox`` 加入可空 ``delivered_at TIMESTAMP(6)``,
而 ``0070_retire_draft_claim_epoch`` 暂留了 ``delivered_at_us``,因为当时 ``runtime_delivery_sql``
的未投递判定与 ACK 写入仍落在该草案列上。

随着 ``runtime_delivery_sql`` 完整切换至 canonical ``delivered_at``(naive UTC ``TIMESTAMP(6)``,
由 ``speechnexus_portable_sql.claims.utc_from_epoch_us`` 换算写入),并在同一提交同步
``runtime_delivery_schema.runtime_delivery_grants``、``coordination_grants.SPEECH_UPDATES``、
``scripts/dev-env/coordination-grants.py`` 与 ``job_schema.JOB_DDL``:

1. 若存量库在切换前已有 ``delivered_at_us IS NOT NULL`` 且 ``delivered_at IS NULL`` 的已投递行,
   先按 UTC 纪元微秒折算回填到 ``delivered_at``,不丢失任何历史已投递事实;
2. 删除建在 ``(event_kind, delivered_at_us, event_id)`` 上的旧索引 ``idx_outbox_pending_kind``,
   ``DROP COLUMN IF EXISTS delivered_at_us``,并在 ``(event_kind, delivered_at, event_id)`` 上
   重建 ``idx_outbox_pending_kind``;
3. ``downgrade`` 与 ``0070`` 同形直接 ``raise``:删列是单向步骤,越过本修订后重跑依赖
   ``delivered_at_us`` 的旧迁移以 ``42703`` 失败,回退只能走已批准的备份恢复。
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0094_retire_delivered_at_us"
down_revision = "0093_runtime_budget_revisions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    has_draft_column = (
        op.get_bind()
        .execute(
            text(
                "SELECT EXISTS ("
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() "
                "AND table_name = 'coordination_outbox' "
                "AND column_name = 'delivered_at_us'"
                ")"
            )
        )
        .scalar_one()
    )
    if has_draft_column:
        op.execute(
            "UPDATE coordination_outbox "
            "SET delivered_at = (TIMESTAMPTZ 'epoch' + delivered_at_us * INTERVAL '1 microsecond') "
            "AT TIME ZONE 'UTC' "
            "WHERE delivered_at IS NULL AND delivered_at_us IS NOT NULL"
        )
    op.execute("DROP INDEX IF EXISTS idx_outbox_pending_kind")
    op.execute("ALTER TABLE coordination_outbox DROP COLUMN IF EXISTS delivered_at_us")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_outbox_pending_kind "
        "ON coordination_outbox (event_kind, delivered_at, event_id)"
    )


def downgrade() -> None:
    raise RuntimeError(
        "Retiring coordination_outbox.delivered_at_us is a one-way step (#1224): re-running "
        "legacy delivered_at_us migrations now fails with 42703, so restore an approved backup "
        "instead"
    )
