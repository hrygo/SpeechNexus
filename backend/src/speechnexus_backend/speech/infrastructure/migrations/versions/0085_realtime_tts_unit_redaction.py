"""Clear confirmed realtime TTS command bodies while retaining their tombstones."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    realtime_tts_unit_redaction_ddl,
)

revision = "0085_realtime_tts_unit_redaction"
down_revision = "0084_realtime_tts_text_events"
branch_labels = None
depends_on = None


def upgrade() -> None:
    config = op.get_context().config
    if config is None:
        raise RuntimeError("Realtime TTS redaction requires the migration schema")
    schema = config.attributes["schema"]
    for statement in realtime_tts_unit_redaction_ddl(schema):
        op.execute(statement)


def downgrade() -> None:
    # Keep tombstones on binary rollback. Erased bodies cannot be recovered.
    pass
