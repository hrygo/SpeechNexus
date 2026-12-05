"""Expose verified realtime TTS admission facts without the private command."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    REALTIME_TTS_PROFILE_DDL,
    REALTIME_TTS_PROFILE_VIEW,
)

revision = "0083_realtime_tts_profiles"
down_revision = "0082_realtime_tts_units"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(REALTIME_TTS_PROFILE_DDL)


def downgrade() -> None:
    op.execute(f"DROP VIEW {REALTIME_TTS_PROFILE_VIEW}")
