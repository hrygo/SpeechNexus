"""Keep immutable media observations from the independent PCM verifier."""

from alembic import op
from sqlalchemy import text

from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    PCM_OBSERVATION_DDL,
    PCM_OBSERVATIONS,
)

revision = "0091_realtime_pcm_observations"
down_revision = "0090_realtime_qual_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(PCM_OBSERVATION_DDL)


def downgrade() -> None:
    op.execute(f"LOCK TABLE {PCM_OBSERVATIONS} IN SHARE ROW EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(text(f"SELECT EXISTS (SELECT 1 FROM {PCM_OBSERVATIONS})"))
        .scalar_one()
    ):
        raise RuntimeError("Realtime PCM observation history requires preservation")
    op.execute(f"DROP TABLE {PCM_OBSERVATIONS}")
