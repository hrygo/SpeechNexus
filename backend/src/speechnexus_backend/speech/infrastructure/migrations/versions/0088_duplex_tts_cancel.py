"""Persist duplex TTS cancellation without changing the parent session or ASR stage."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TTS_CANCELLATION_RECEIPTS,
    TTS_CANCELLATIONS,
)

revision = "0088_duplex_tts_cancel"
down_revision = "0087_duplex_tts_deletion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_realtime_connection_full_pin
            ON speech_realtime_session_connections
            (deployment_id, session_id, connection_id, stream_epoch, operation_id, attempt_id)
        """
    )
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TTS_CANCELLATIONS} (
            deployment_id TEXT COLLATE "C" NOT NULL,
            session_id TEXT COLLATE "C" NOT NULL,
            connection_id VARCHAR(128) COLLATE "C" NOT NULL,
            stream_epoch BIGINT NOT NULL,
            operation_id VARCHAR(128) COLLATE "C" NOT NULL,
            attempt_id VARCHAR(128) COLLATE "C" NOT NULL,
            lease_id VARCHAR(128) COLLATE "C" NOT NULL UNIQUE,
            workspace_id TEXT COLLATE "C" NOT NULL,
            requested_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (deployment_id, session_id),
            FOREIGN KEY
                (deployment_id, session_id, connection_id, stream_epoch, operation_id, attempt_id)
                REFERENCES speech_realtime_session_connections
                (deployment_id, session_id, connection_id, stream_epoch, operation_id, attempt_id),
            FOREIGN KEY (deployment_id, workspace_id, session_id)
                REFERENCES speech_realtime_sessions (deployment_id, workspace_id, session_id),
            FOREIGN KEY (lease_id, operation_id, attempt_id)
                REFERENCES admission_leases (lease_id, operation_id, attempt_id)
        )
        """
    )
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {TTS_CANCELLATION_RECEIPTS} (
            deployment_id TEXT COLLATE "C" NOT NULL,
            workspace_id TEXT COLLATE "C" NOT NULL,
            key_digest VARCHAR(71) COLLATE "C" NOT NULL,
            session_id TEXT COLLATE "C" NOT NULL,
            accepted BOOLEAN NOT NULL,
            result_status TEXT COLLATE "C" NOT NULL,
            result_cleanup_state TEXT COLLATE "C" NOT NULL,
            requested_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (deployment_id, workspace_id, key_digest),
            FOREIGN KEY (deployment_id, workspace_id, session_id)
                REFERENCES speech_realtime_sessions (deployment_id, workspace_id, session_id),
            CHECK (
                (accepted AND result_status IN ('accepted', 'running')
                    AND result_cleanup_state IN ('pending', 'quarantined'))
                OR (NOT accepted AND result_status IN ('succeeded', 'cancelled', 'failed')
                    AND result_cleanup_state = 'complete')
            )
        )
        """
    )


def downgrade() -> None:
    # Preserve accepted fences and their original receipts across version changes.
    pass
