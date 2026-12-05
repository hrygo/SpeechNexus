"""Retain original realtime TTS text acknowledgments and command digests."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_text_schema import (
    REALTIME_TTS_TEXT_EVENT_DDL,
)

revision = "0084_realtime_tts_text_events"
down_revision = "0083_realtime_tts_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(REALTIME_TTS_TEXT_EVENT_DDL)


def downgrade() -> None:
    # A binary rollback preserves acknowledgments already sent to a peer.
    pass
