"""Optional Gateway grants for realtime session fencing and stream claims."""

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TTS_CANCELLATION_PIN_COLUMNS,
    TTS_CANCELLATIONS,
)
from speechnexus_portable_sql.vendor import sql

_READ_COLUMNS = {
    "speech_realtime_session_connections": (
        "operation_id",
        "attempt_id",
        "connection_id",
        "stream_epoch",
        "deployment_id",
        "session_id",
        "admission_request_digest",
    ),
    "speech_realtime_session_closures": ("deployment_id", "session_id", "close_mode"),
    TTS_CANCELLATIONS: TTS_CANCELLATION_PIN_COLUMNS,
}


def gateway_realtime_fence_grants(schema: str, role: str) -> tuple[str, ...]:
    """Grant the pin and cancellation facts read under the existing attempt lock."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    grantee = sql.Identifier(role)
    return tuple(
        sql.SQL("GRANT SELECT ({}) ON {} TO {}")
        .format(
            sql.SQL(", ").join(sql.Identifier(column) for column in columns),
            sql.Identifier(schema, table),
            grantee,
        )
        .as_string()
        for table, columns in _READ_COLUMNS.items()
    )


def gateway_realtime_stream_claim_grants(schema: str, role: str) -> tuple[str, ...]:
    """Allow the control writer to read and append claims for original submits."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        sql.SQL(
            "GRANT SELECT (submit_intent_id), INSERT (submit_intent_id, claimed_at_us) ON {} TO {}"
        )
        .format(sql.Identifier(schema, "gateway_realtime_stream_claims"), sql.Identifier(role))
        .as_string(),
    )


def gateway_realtime_asr_segment_grants(schema: str, role: str) -> tuple[str, ...]:
    """The Gateway may append and reconcile original send intents and terminal facts."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return tuple(
        sql.SQL("GRANT SELECT, INSERT ON {} TO {}")
        .format(sql.Identifier(schema, table), sql.Identifier(role))
        .as_string()
        for table in ("gateway_realtime_asr_segments", "gateway_realtime_asr_segment_terminals")
    )


def gateway_realtime_pcm_profile_grants(schema: str, role: str) -> tuple[str, ...]:
    """The read-only view exposes the transport bounds and stage role only."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        sql.SQL(
            "GRANT SELECT (lease_id, stage_role, encoding, sample_rate_hz, channels, "
            "input_credit_samples, max_message_bytes, max_input_chunk_ms, max_segment_ms, "
            "max_session_duration_ms) ON {} TO {}"
        )
        .format(sql.Identifier(schema, "gateway_realtime_pcm_profiles"), sql.Identifier(role))
        .as_string(),
    )
