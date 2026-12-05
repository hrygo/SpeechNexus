"""Persist original native realtime ASR sends and their matching terminal facts."""

from alembic import op

revision = "0081_realtime_asr_segments"
down_revision = "0080_realtime_pcm_profiles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS gateway_realtime_asr_segments (
            submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL
                REFERENCES gateway_realtime_stream_claims (submit_intent_id),
            segment_seq BIGINT NOT NULL CHECK (segment_seq >= 0),
            stream_id VARCHAR(128) COLLATE "C" NOT NULL,
            stream_epoch BIGINT NOT NULL CHECK (stream_epoch BETWEEN 1 AND 4294967295),
            start_sample BIGINT NOT NULL CHECK (start_sample >= 0),
            end_sample BIGINT NOT NULL CHECK (end_sample > start_sample),
            sample_rate_hz INTEGER NOT NULL CHECK (sample_rate_hz IN (16000, 24000, 48000)),
            wire_pcm_digest VARCHAR(71) COLLATE "C" NOT NULL CHECK (length(wire_pcm_digest) = 71),
            native_pcm_digest VARCHAR(71) COLLATE "C" NOT NULL
                CHECK (length(native_pcm_digest) = 71),
            native_sample_count INTEGER NOT NULL CHECK (native_sample_count BETWEEN 1 AND 480000),
            native_request_id VARCHAR(68) COLLATE "C" NOT NULL UNIQUE,
            served_model VARCHAR(128) COLLATE "C" NOT NULL,
            policy_document VARCHAR(2048) COLLATE "C" NOT NULL,
            policy_digest VARCHAR(71) COLLATE "C" NOT NULL CHECK (length(policy_digest) = 71),
            recorded_at_us BIGINT NOT NULL CHECK (recorded_at_us > 0),
            PRIMARY KEY (submit_intent_id, segment_seq)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS gateway_realtime_asr_segment_terminals (
            submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL,
            segment_seq BIGINT NOT NULL,
            engine_request_id VARCHAR(79) COLLATE "C" NOT NULL,
            observed_at_us BIGINT NOT NULL CHECK (observed_at_us > 0),
            PRIMARY KEY (submit_intent_id, segment_seq),
            FOREIGN KEY (submit_intent_id, segment_seq)
                REFERENCES gateway_realtime_asr_segments (submit_intent_id, segment_seq)
        )
        """
    )


def downgrade() -> None:
    # A binary rollback must retain pending or completed sends and their identities.
    pass
