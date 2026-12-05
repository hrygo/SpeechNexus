"""Preserve exact realtime TTS retirement observations for the original sends."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    REALTIME_TTS_COMPLETION_DDL,
)

revision = "0089_realtime_tts_retirement"
down_revision = "0088_duplex_tts_cancel"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in REALTIME_TTS_COMPLETION_DDL:
        op.execute(statement)


def downgrade() -> None:
    # Stop observations remain available across a version rollback.
    pass
