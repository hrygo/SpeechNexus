"""把 0073 之前就已放弃的行补上它们的判定时刻 (#1323 的实战补丁).

``0073_cancellation_judged_at`` 只加列、历史行留 NULL,理由是「历史行没有记录过这个时刻」.
真实集群的演练推翻了这半句: 账本里 8 条 ``last_outcome='exhausted'`` 的行,
``updated_at_us`` 与 ``next_check_at_us`` 相等 -- 最后一次写这行的语句就是放弃判定那句
(``_RECORD_EXHAUSTED`` 同一条 UPDATE 写 ``last_outcome``、``settled_at_us`` 与
``updated_at_us``). 也就是说这个时刻**记过**,只是记在旧列里.

于是本修订做一件很窄的事: 把 ``judged_at_us`` 为 NULL 且已是 ``exhausted`` 的行的
``updated_at_us`` 复制过去. 它不改变判定时刻的语义 -- 仍是排程决定、不是算力停止的证据,
也不释放槽位 -- 只是让「``exhausted`` 必有时刻」这条不变量对历史行同样成立,否则体检器的
``abandoned_judgments`` 会在真实集群上永久报红,哨兵等于失效.

revision id 只有 26 个字符是有原因的: ``alembic_version.version_num`` 是 ``VARCHAR(32)``,
第一次用 ``0074_cancellation_judged_backfill`` (33 字符) 在真实集群上就撞了
``StringDataRightTruncation`` -- DDL 已执行、版本戳写不进去,整笔事务回滚. 宽度约束现在有
``tests/ci/test_migration_revision_width.py`` 守住.

``downgrade`` 是**有意为之的空操作**: 这一刻的值与 ``_RECORD_EXHAUSTED`` 正常写入的值无法
区分,反向清空会把真实时刻一起抹掉. 要撤就撤 ``0073`` 的列 (它自带 ``downgrade``).
"""

from __future__ import annotations

from alembic import op

from speechnexus_backend.speech.infrastructure.job_cancellation_fence_schema import (
    RECONCILIATION_TABLE,
)

revision = "0074_cancellation_backfill"
down_revision = "0073_cancellation_judged_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 幂等:第二次执行没有 NULL 行可补;带 ``last_outcome`` 条件是为了不把非放弃行的
    # ``updated_at_us`` 误当判定时刻(列级 CHECK 也会拒绝)。
    op.execute(
        f"UPDATE {RECONCILIATION_TABLE} SET judged_at_us = updated_at_us "
        "WHERE last_outcome = 'exhausted' AND judged_at_us IS NULL"
    )


def downgrade() -> None:
    # 见模块 docstring:补出来的值与正常写入的值不可区分,清空就等于毁证据。
    pass
