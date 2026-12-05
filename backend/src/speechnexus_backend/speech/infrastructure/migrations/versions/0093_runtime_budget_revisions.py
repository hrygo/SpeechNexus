"""Keep evidence for an in-place steady budget adjustment."""

from alembic import op
from sqlalchemy import text

revision = "0093_runtime_budget_revisions"
down_revision = "0092_tts_slot_waiters"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""CREATE TABLE runtime_budget_revisions (
        revision_id VARCHAR(128) COLLATE "C" PRIMARY KEY,
        instance_id VARCHAR(128) COLLATE "C" NOT NULL,
        instance_generation BIGINT NOT NULL,
        target_node_id VARCHAR(128) COLLATE "C" NOT NULL,
        prepare_intent_id VARCHAR(128) COLLATE "C" NOT NULL,
        previous_revision_id VARCHAR(128) COLLATE "C" REFERENCES runtime_budget_revisions,
        steady_unified_physical_memory_bytes BIGINT NOT NULL
            CHECK (steady_unified_physical_memory_bytes >= 0),
        steady_cpu_decode_millicores BIGINT NOT NULL CHECK (steady_cpu_decode_millicores >= 0),
        per_slot_unified_physical_memory_bytes BIGINT NOT NULL
            CHECK (per_slot_unified_physical_memory_bytes >= 0),
        per_slot_cpu_decode_millicores BIGINT NOT NULL CHECK (per_slot_cpu_decode_millicores >= 0),
        request_digest VARCHAR(71) COLLATE "C" NOT NULL
            CHECK (request_digest ~ '^sha256:[0-9a-f]{64}$'),
        request_document TEXT NOT NULL,
        previous_budget_document TEXT NOT NULL,
        FOREIGN KEY (instance_id, instance_generation) REFERENCES engine_instances,
        FOREIGN KEY (target_node_id, prepare_intent_id) REFERENCES runtime_instance_intents,
        UNIQUE (instance_id, instance_generation, revision_id,
            steady_unified_physical_memory_bytes, steady_cpu_decode_millicores,
            per_slot_unified_physical_memory_bytes, per_slot_cpu_decode_millicores)
    )""")
    op.execute(
        'ALTER TABLE engine_instances ADD COLUMN budget_revision_id VARCHAR(128) COLLATE "C"'
    )
    op.execute("""ALTER TABLE engine_instances ADD CONSTRAINT engine_budget_revision_fk
        FOREIGN KEY (instance_id, instance_generation, budget_revision_id,
            steady_unified_physical_memory_bytes, steady_cpu_decode_millicores,
            per_slot_unified_physical_memory_bytes, per_slot_cpu_decode_millicores)
        REFERENCES runtime_budget_revisions (instance_id, instance_generation, revision_id,
            steady_unified_physical_memory_bytes, steady_cpu_decode_millicores,
            per_slot_unified_physical_memory_bytes, per_slot_cpu_decode_millicores)""")


def downgrade() -> None:
    op.execute("LOCK TABLE runtime_budget_revisions IN SHARE ROW EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(text("SELECT EXISTS (SELECT 1 FROM runtime_budget_revisions)"))
        .scalar_one()
    ):
        raise RuntimeError("Runtime resource budget history requires preservation")
    op.execute("ALTER TABLE engine_instances DROP CONSTRAINT engine_budget_revision_fk")
    op.execute("ALTER TABLE engine_instances DROP COLUMN budget_revision_id")
    op.execute("DROP TABLE runtime_budget_revisions")
