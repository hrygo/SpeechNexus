"""Pin one admitted connection to a pre-created realtime session."""

from alembic import op

revision = "0077_realtime_connection"
down_revision = "0076_realtime_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS speech_realtime_session_connections (
            deployment_id TEXT COLLATE "C" NOT NULL,
            session_id TEXT COLLATE "C" NOT NULL,
            connection_id VARCHAR(128) COLLATE "C" NOT NULL UNIQUE,
            stream_epoch BIGINT NOT NULL DEFAULT 1 CHECK (stream_epoch = 1),
            operation_id VARCHAR(128) COLLATE "C" NOT NULL,
            attempt_id VARCHAR(128) COLLATE "C" NOT NULL,
            admission_request_digest VARCHAR(71) COLLATE "C" NOT NULL,
            admitted_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY (deployment_id, session_id),
            UNIQUE (operation_id, attempt_id),
            FOREIGN KEY (deployment_id, session_id)
                REFERENCES speech_realtime_sessions (deployment_id, session_id),
            FOREIGN KEY (operation_id, attempt_id)
                REFERENCES admission_attempts (operation_id, attempt_id)
        )
        """
    )


def downgrade() -> None:
    # Retain the original association between a connection and its reservation.
    pass
