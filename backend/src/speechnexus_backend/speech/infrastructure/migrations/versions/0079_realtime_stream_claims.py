"""Persist the first Gateway stream attachment to an original submit."""

from alembic import op

revision = "0079_realtime_stream_claims"
down_revision = "0078_realtime_session_closure"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS gateway_realtime_stream_claims (
            submit_intent_id VARCHAR(128) COLLATE "C" PRIMARY KEY
                REFERENCES submit_intents (submit_intent_id),
            claimed_at_us BIGINT NOT NULL CHECK (claimed_at_us > 0)
        )
        """
    )


def downgrade() -> None:
    # Preserve claims across a binary rollback so a later upgrade cannot reopen an epoch.
    pass
