"""Expose the admitted PCM parameters to the Gateway without the private command."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_duplex_profile_schema import (
    REALTIME_PCM_PROFILE_DDL,
)

revision = "0080_realtime_pcm_profiles"
down_revision = "0079_realtime_stream_claims"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(REALTIME_PCM_PROFILE_DDL)


def downgrade() -> None:
    op.execute("DROP VIEW gateway_realtime_pcm_profiles")
