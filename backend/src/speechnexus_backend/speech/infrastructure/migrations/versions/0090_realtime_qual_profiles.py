"""Separate authorized realtime qualification profiles from ordinary Gateway readership."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_duplex_profile_schema import (
    realtime_duplex_profile_ddl,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    REALTIME_QUALIFICATION_SCOPE_SQL,
    REALTIME_TTS_QUALIFICATION_PROFILE_DDL,
    REALTIME_TTS_QUALIFICATION_PROFILE_VIEW,
)

revision = "0090_realtime_qual_profiles"
down_revision = "0089_realtime_tts_retirement"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for statement in realtime_duplex_profile_ddl(
        include_duplex=True, exclude_qualification_scope=True
    ):
        op.execute(statement)
    op.execute(REALTIME_TTS_QUALIFICATION_PROFILE_DDL)


def downgrade() -> None:
    op.execute("LOCK TABLE speech_realtime_sessions IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"""DO $$
    BEGIN
        IF EXISTS (
            SELECT 1 FROM speech_realtime_sessions AS p WHERE {REALTIME_QUALIFICATION_SCOPE_SQL}
        ) THEN
            RAISE EXCEPTION 'Realtime qualification history requires the private profile fence';
        END IF;
    END;
    $$""")
    op.execute(f"DROP VIEW {REALTIME_TTS_QUALIFICATION_PROFILE_VIEW}")
    for statement in realtime_duplex_profile_ddl(include_duplex=True):
        op.execute(statement)
