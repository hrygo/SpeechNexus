"""Persist duplex TTS cancellation without changing the parent session or ASR stage."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_schema import (
    REALTIME_TTS_CANCELLATION_DDL,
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
    for statement in REALTIME_TTS_CANCELLATION_DDL:
        op.execute(statement)


def downgrade() -> None:
    # Preserve accepted fences and their original receipts across version changes.
    pass
