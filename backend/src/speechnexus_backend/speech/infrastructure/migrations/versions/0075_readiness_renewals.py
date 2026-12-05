"""Create an append-only readiness receipt chain for managed native TTS."""

from alembic import op

from speechnexus_backend.speech.infrastructure.readiness_renewal_schema import (
    READINESS_RENEWAL_DDL,
)

revision = "0075_readiness_renewals"
down_revision = "0074_cancellation_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(READINESS_RENEWAL_DDL)


def downgrade() -> None:
    # Retain historical receipts and original results. The previous release has
    # no renewal reader and evaluates the original receipt's own expiry.
    pass
