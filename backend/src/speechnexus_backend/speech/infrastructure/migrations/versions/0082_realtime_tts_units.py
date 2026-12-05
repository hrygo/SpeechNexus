"""Persist original realtime TTS send permits and validated native done facts."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import REALTIME_TTS_UNIT_DDL

revision = "0082_realtime_tts_units"
down_revision = "0081_realtime_asr_segments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in REALTIME_TTS_UNIT_DDL:
        op.execute(statement)


def downgrade() -> None:
    # Binary rollback preserves all sends and their native completion observations.
    pass
