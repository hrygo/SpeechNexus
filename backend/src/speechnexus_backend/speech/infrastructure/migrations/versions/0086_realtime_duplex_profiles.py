"""Project each original duplex stage through the existing Gateway profile ports."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_duplex_profile_schema import (
    realtime_duplex_profile_ddl,
)

revision = "0086_realtime_duplex_profiles"
down_revision = "0085_realtime_tts_unit_redaction"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in realtime_duplex_profile_ddl(include_duplex=True):
        op.execute(statement)


def downgrade() -> None:
    for statement in realtime_duplex_profile_ddl(include_duplex=False):
        op.execute(statement)
