"""Persist TTS admission order and the original eligibility deadline."""

from alembic import op
from sqlalchemy import text

from speechnexus_backend.speech.infrastructure.realtime_deferred_tts_sql import DEFERRED_TTS
from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
    ELIGIBLE_TTS_SLOT_WAITERS,
    TTS_SLOT_WAITERS,
)

revision = "0092_tts_slot_waiters"
down_revision = "0091_realtime_pcm_observations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(f"""CREATE TABLE {DEFERRED_TTS} (
        deployment_id TEXT COLLATE "C" NOT NULL,
        workspace_id TEXT COLLATE "C" NOT NULL,
        parent_session_id TEXT COLLATE "C" NOT NULL,
        child_session_id TEXT COLLATE "C" NOT NULL,
        start_digest VARCHAR(71) COLLATE "C" NOT NULL
            CHECK (start_digest ~ '^sha256:[0-9a-f]{{64}}$'),
        PRIMARY KEY (deployment_id, parent_session_id),
        UNIQUE (deployment_id, child_session_id),
        CHECK (parent_session_id <> child_session_id),
        FOREIGN KEY (deployment_id, workspace_id, parent_session_id)
            REFERENCES speech_realtime_sessions (deployment_id, workspace_id, session_id),
        FOREIGN KEY (deployment_id, workspace_id, child_session_id)
            REFERENCES speech_realtime_sessions (deployment_id, workspace_id, session_id)
    )""")
    op.execute(f"""CREATE TABLE {TTS_SLOT_WAITERS} (
        operation_id VARCHAR(128) COLLATE "C" PRIMARY KEY,
        pool_id VARCHAR(128) COLLATE "C" NOT NULL REFERENCES resource_pools (pool_id),
        intent_digest VARCHAR(71) COLLATE "C" NOT NULL
            CHECK (intent_digest ~ '^sha256:[0-9a-f]{{64}}$'),
        deadline_at_us BIGINT NOT NULL CHECK (deadline_at_us > 0),
        queue_order BIGINT GENERATED ALWAYS AS IDENTITY,
        realtime_deployment_id VARCHAR(128) COLLATE "C",
        realtime_session_id VARCHAR(128) COLLATE "C",
        UNIQUE (realtime_deployment_id, realtime_session_id),
        FOREIGN KEY (realtime_deployment_id, realtime_session_id)
            REFERENCES speech_realtime_sessions (deployment_id,session_id) MATCH FULL
    )""")
    op.execute(
        f"CREATE INDEX {TTS_SLOT_WAITERS}_pool_deadline "
        f"ON {TTS_SLOT_WAITERS} (pool_id, deadline_at_us)"
    )
    op.execute(f"""CREATE VIEW {ELIGIBLE_TTS_SLOT_WAITERS} AS
        SELECT w.operation_id, w.pool_id, w.deadline_at_us, w.queue_order
          FROM {TTS_SLOT_WAITERS} w
          LEFT JOIN speech_realtime_sessions r ON r.deployment_id = w.realtime_deployment_id
               AND r.session_id = w.realtime_session_id
         WHERE r.closed_at IS NULL
           AND NOT EXISTS (
               SELECT 1 FROM admission_operations a WHERE a.operation_id = w.operation_id
           )
           AND NOT EXISTS (
               SELECT 1 FROM speech_tts_cancellation c WHERE c.operation_id = w.operation_id
           )""")


def downgrade() -> None:
    op.execute(f"LOCK TABLE {DEFERRED_TTS} IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"LOCK TABLE {TTS_SLOT_WAITERS} IN SHARE ROW EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {TTS_SLOT_WAITERS}) "
                f"OR EXISTS (SELECT 1 FROM {DEFERRED_TTS})"
            )
        )
        .scalar_one()
    ):
        raise RuntimeError("TTS slot admission history requires preservation")
    op.execute(f"DROP VIEW {ELIGIBLE_TTS_SLOT_WAITERS}")
    op.execute(f"DROP TABLE {TTS_SLOT_WAITERS}")
    op.execute(f"DROP TABLE {DEFERRED_TTS}")
