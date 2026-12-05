"""Resolve duplex TTS deletion through its original, isolated stage authority."""

from alembic import op

from speechnexus_backend.speech.infrastructure.realtime_tts_unit_schema import (
    realtime_tts_deletion_facts_ddl,
)

revision = "0087_duplex_tts_deletion"
down_revision = "0086_realtime_duplex_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    _replace_facts(include_duplex=True)


def downgrade() -> None:
    # Restoring unary-only lookup preserves all confirmed tombstones.
    _replace_facts(include_duplex=False)


def _replace_facts(*, include_duplex: bool) -> None:
    config = op.get_context().config
    if config is None:
        raise RuntimeError("Realtime TTS deletion requires the migration schema")
    schema = config.attributes["schema"]
    op.execute(realtime_tts_deletion_facts_ddl(schema, include_duplex=include_duplex))
