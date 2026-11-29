"""给取消对账账本补「放弃判定」的审计时刻 ``judged_at_us``(#1323)。

``speech_job_cancellation_reconciliations`` 只有两种「不再重试」的形状:``settled_at_us``
非空(且 ``last_outcome='settled'``),或 ``last_outcome='exhausted'``。后者是 ``claim_due``
永久跳过的唯一标记,但它过去**没有任何时间点**——``settled_at_us`` 的列级约束只允许
``settled``,于是「系统什么时候决定不再重试」在账本里查不到。

本修订只加一列,不改既有语义:

* ``judged_at_us`` 是**排程决定**的时刻,不是算力停止的证据;它不释放槽位、不参与
  ``claim_due`` 的判据、也不能替代 ``execution_stop_evidence``;
* 列级约束 ``judged_at_us IS NULL OR last_outcome = 'exhausted'`` 让这个时刻与它命名的
  判定无法各说一套;
* 旧行回填为 NULL(历史行没有记录过这个时刻,不能编造),``downgrade`` 只删这一列。

列本身只在这里出现:表创建仍由 ``0035_job_cancellation_fences`` 按
``job_cancellation_fence_schema.py`` 的建表文本执行,既有安装走本文件的加法迁徙
(与 ``0045`` 给 pronunciation 表补列同一种做法)。
"""

from __future__ import annotations

from alembic import op

from speechnexus_backend.speech.infrastructure.job_cancellation_fence_schema import (
    RECONCILIATION_TABLE,
)

revision = "0073_cancellation_judged_at"
down_revision = "0072_readiness_voids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        f"ALTER TABLE {RECONCILIATION_TABLE} ADD COLUMN IF NOT EXISTS "
        "judged_at_us BIGINT CHECK (judged_at_us IS NULL "
        "OR judged_at_us BETWEEN 0 AND 253402300799999999)"
    )
    # 重入安全:0066 的「版本戳回退再 upgrade」用例会重跑这一段,而
    # ``ADD CONSTRAINT`` 没有 IF NOT EXISTS。先删同名再建,和 ``downgrade`` 对称。
    op.execute(
        f"ALTER TABLE {RECONCILIATION_TABLE} "
        "DROP CONSTRAINT IF EXISTS speech_job_cancellation_reconciliations_judged_check"
    )
    op.execute(
        f"ALTER TABLE {RECONCILIATION_TABLE} ADD CONSTRAINT "
        "speech_job_cancellation_reconciliations_judged_check "
        "CHECK (judged_at_us IS NULL OR last_outcome = 'exhausted')"
    )


def downgrade() -> None:
    op.execute(
        f"ALTER TABLE {RECONCILIATION_TABLE} "
        "DROP CONSTRAINT IF EXISTS speech_job_cancellation_reconciliations_judged_check"
    )
    op.execute(f"ALTER TABLE {RECONCILIATION_TABLE} DROP COLUMN IF EXISTS judged_at_us")
