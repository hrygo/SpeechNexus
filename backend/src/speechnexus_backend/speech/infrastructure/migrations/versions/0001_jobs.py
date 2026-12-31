"""Production coordination Job identity and atomic initial outbox fact."""

from alembic import op

from speechnexus_backend.speech.infrastructure.job_schema import JOB_DDL

revision = "0001_jobs"
down_revision = None
branch_labels = None
depends_on = None

#: ``0001`` 的职责是创建**当时**的草案形状。草案 epoch 列 ``claim_expires_at_us`` 与
#: ``delivered_at_us`` 已分别在 ``0070`` 与 ``0094`` 退役,不再属于 ``JOB_DDL``(head 形状与
#: InnoDB 验证 schema 来源);但 ``0005``/``0008``/``0064``/``0065`` 的历史迁移语句读它们,
#: 迁移链必须能从空库重放到 head。因此历史草案列留在这条已发布修订里:对已在 ``0001`` 之后的库
#: 无影响,对空库则保持与当时一致的形状。
_LEGACY_DRAFT_COLUMNS: tuple[str, ...] = (
    "ALTER TABLE coordination_jobs ADD COLUMN claim_expires_at_us BIGINT NOT NULL "
    "DEFAULT 0 CHECK (claim_expires_at_us >= 0)",
    "ALTER TABLE coordination_outbox ADD COLUMN delivered_at_us BIGINT "
    "CHECK (delivered_at_us >= 0)",
)


def upgrade() -> None:
    for statement in JOB_DDL:
        op.execute(statement)
    for statement in _LEGACY_DRAFT_COLUMNS:
        op.execute(statement)


def downgrade() -> None:
    # These tables contain durable execution/idempotency evidence. Roll back
    # application code or restore an approved backup; never silently erase them.
    raise RuntimeError("Destructive Job/outbox downgrade requires an explicit recovery plan")
