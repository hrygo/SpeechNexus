"""Persist realtime session intent and immutable command receipts before admission."""

from alembic import op

revision = "0076_realtime_sessions"
down_revision = "0075_readiness_renewals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS speech_realtime_sessions (
            deployment_id TEXT COLLATE "C" NOT NULL,
            workspace_id TEXT COLLATE "C" NOT NULL,
            session_id TEXT COLLATE "C" NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL CHECK (expires_at > created_at),
            closed_at TIMESTAMPTZ CHECK (closed_at >= created_at AND closed_at < expires_at),
            request JSONB NOT NULL CHECK (jsonb_typeof(request) = 'object'),
            effective_configuration JSONB NOT NULL
                CHECK (jsonb_typeof(effective_configuration) = 'object'),
            limits JSONB NOT NULL CHECK (jsonb_typeof(limits) = 'object'),
            command JSONB NOT NULL CHECK (jsonb_typeof(command) = 'object'),
            PRIMARY KEY (deployment_id, session_id),
            UNIQUE (deployment_id, workspace_id, session_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS speech_realtime_session_receipts (
            deployment_id TEXT COLLATE "C" NOT NULL,
            workspace_id TEXT COLLATE "C" NOT NULL,
            operation TEXT COLLATE "C" NOT NULL,
            key_digest VARCHAR(71) COLLATE "C" NOT NULL,
            request_digest VARCHAR(71) COLLATE "C" NOT NULL,
            session_id TEXT COLLATE "C" NOT NULL,
            result_status TEXT COLLATE "C" NOT NULL,
            result_closed_at TIMESTAMPTZ,
            PRIMARY KEY (deployment_id, workspace_id, operation, key_digest),
            FOREIGN KEY (deployment_id, workspace_id, session_id)
                REFERENCES speech_realtime_sessions (deployment_id, workspace_id, session_id),
            CHECK (
                (operation = 'create' AND result_status = 'created' AND result_closed_at IS NULL)
                OR
                (operation = 'cancel' AND result_status IN ('closed', 'expired')
                    AND result_closed_at IS NOT NULL)
            )
        )
        """
    )


def downgrade() -> None:
    # Earlier versions do not consume the session relations. Retain original
    # intent and replay receipts so reinstating the feature preserves identity.
    pass
