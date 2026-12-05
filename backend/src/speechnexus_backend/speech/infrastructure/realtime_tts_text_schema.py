"""Gateway-private realtime TTS text command digests and original acknowledgments."""

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_portable_sql.vendor import sql

REALTIME_TTS_TEXT_EVENTS = "gateway_realtime_tts_text_events"

REALTIME_TTS_TEXT_EVENT_DDL = f"""
CREATE TABLE IF NOT EXISTS {REALTIME_TTS_TEXT_EVENTS} (
    submit_intent_id VARCHAR(128) COLLATE "C" NOT NULL
        REFERENCES gateway_realtime_stream_claims (submit_intent_id),
    text_seq BIGINT NOT NULL CHECK (text_seq >= 0),
    event_digest VARCHAR(71) COLLATE "C" NOT NULL CHECK (length(event_digest) = 71),
    accepted_codepoints BIGINT NOT NULL CHECK (accepted_codepoints >= 0),
    committed_codepoints BIGINT NOT NULL CHECK (
        committed_codepoints >= 0 AND committed_codepoints <= accepted_codepoints
    ),
    credit_codepoints BIGINT NOT NULL CHECK (credit_codepoints >= accepted_codepoints),
    finished SMALLINT NOT NULL CHECK (finished IN (0, 1)),
    PRIMARY KEY (submit_intent_id, text_seq)
)
"""


def gateway_realtime_tts_text_grants(schema: str, role: str) -> tuple[str, ...]:
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        sql.SQL("GRANT SELECT, INSERT ON {} TO {}")
        .format(sql.Identifier(schema, REALTIME_TTS_TEXT_EVENTS), sql.Identifier(role))
        .as_string(),
    )
