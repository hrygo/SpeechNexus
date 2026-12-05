"""Keep immutable media observations from the independent PCM verifier."""

from alembic import op
from sqlalchemy import text

from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    PCM_OBSERVATIONS,
)
from speechnexus_portable_sql.realtime_fence import QUALIFICATION_REALTIME_TERMINAL_EVENTS

revision = "0091_realtime_pcm_observations"
down_revision = "0090_realtime_qual_profiles"
branch_labels = None
depends_on = None

_MODES = ", ".join(f"'{mode}'" for mode in QUALIFICATION_REALTIME_TERMINAL_EVENTS)


def upgrade() -> None:
    op.execute(f"""CREATE TABLE {PCM_OBSERVATIONS} (
        authorization_id VARCHAR(128) COLLATE "C" PRIMARY KEY REFERENCES
            speech_builtin_voice_probe_admissions (authorization_id),
        mode TEXT NOT NULL CHECK (mode IN ({_MODES})),
        submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL UNIQUE
            REFERENCES submit_intents (submit_intent_id),
        evidence JSONB NOT NULL CHECK (
            pg_catalog.jsonb_typeof(evidence) = 'object'
            AND (evidence ->> 'mode') IS NOT DISTINCT FROM mode
            AND (evidence ->> 'submit_intent_id') IS NOT DISTINCT FROM submit_intent_id
        ),
        evidence_digest VARCHAR(71) COLLATE "C" NOT NULL
            CHECK (evidence_digest ~ '^sha256:[0-9a-f]{{64}}$'),
        recorded_at_us BIGINT NOT NULL CHECK (recorded_at_us > 0)
    )""")


def downgrade() -> None:
    op.execute(f"LOCK TABLE {PCM_OBSERVATIONS} IN SHARE ROW EXCLUSIVE MODE")
    if (
        op.get_bind()
        .execute(text(f"SELECT EXISTS (SELECT 1 FROM {PCM_OBSERVATIONS})"))
        .scalar_one()
    ):
        raise RuntimeError("Realtime PCM observation history requires preservation")
    op.execute(f"DROP TABLE {PCM_OBSERVATIONS}")
