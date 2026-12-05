"""Persist realtime connection closure and the first cancellation response."""

from alembic import op

revision = "0078_realtime_session_closure"
down_revision = "0077_realtime_connection"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS speech_realtime_session_closures (
            deployment_id TEXT COLLATE "C" NOT NULL,
            session_id TEXT COLLATE "C" NOT NULL,
            close_mode TEXT COLLATE "C" NOT NULL CHECK (close_mode IN ('abort', 'drain')),
            close_source TEXT COLLATE "C" NOT NULL
                CHECK (close_source IN ('cancel', 'disconnect', 'deadline')),
            requested_at TIMESTAMPTZ NOT NULL,
            settled_at TIMESTAMPTZ CHECK (settled_at >= requested_at),
            PRIMARY KEY (deployment_id, session_id),
            FOREIGN KEY (deployment_id, session_id)
                REFERENCES speech_realtime_session_connections (deployment_id, session_id),
            CHECK (close_source = 'cancel' OR close_mode = 'abort')
        )
        """
    )
    op.execute(
        """
        ALTER TABLE speech_realtime_session_receipts
            DROP CONSTRAINT IF EXISTS speech_realtime_session_receipts_check,
            ADD CONSTRAINT speech_realtime_session_receipts_check CHECK (
                (operation = 'create' AND result_status = 'created' AND result_closed_at IS NULL)
                OR
                (operation = 'cancel' AND (
                    (result_status = 'draining' AND result_closed_at IS NULL)
                    OR
                    (result_status IN ('closed', 'expired') AND result_closed_at IS NOT NULL)
                ))
            )
        """
    )


def downgrade() -> None:
    # Retain pending closures and the receipts issued for them. Narrowing the
    # receipt check would invalidate recorded outcomes after a version rollback.
    pass
