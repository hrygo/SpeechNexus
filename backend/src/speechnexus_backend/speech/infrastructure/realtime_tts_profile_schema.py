"""Project pinned realtime TTS admission facts to the Gateway writer."""

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_portable_sql.realtime_fence import (
    QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX,
    QUALIFICATION_REALTIME_TERMINAL_EVENTS,
)
from speechnexus_portable_sql.vendor import sql

REALTIME_TTS_PROFILE_VIEW = "gateway_realtime_tts_profiles"
REALTIME_TTS_QUALIFICATION_PROFILE_VIEW = "gateway_realtime_tts_qualification_profiles"
_COLUMNS = (
    "lease_id",
    "sample_rate_hz",
    "max_output_audio_ms",
    "max_message_bytes",
    "max_session_duration_ms",
    "input_credit_codepoints",
    "output_credit_samples",
    "voice_revision_id",
    "gateway_policy_digest",
    "command_digest",
)
_QUALIFICATION_COLUMNS = ("text_event_digests", "terminal_text_kind")
REALTIME_TTS_QUALIFICATION_PROFILE_COLUMNS = _COLUMNS + _QUALIFICATION_COLUMNS


_PROFILE_COLUMNS = """
SELECT l.lease_id,
    c.body #> '{session_command,output,sample_rate_hz}' AS sample_rate_hz,
    c.body #> '{limits,max_output_audio_ms}' AS max_output_audio_ms,
    c.body #> '{limits,max_message_bytes}' AS max_message_bytes,
    c.body #> '{limits,max_session_duration_ms}' AS max_session_duration_ms,
    c.body #> '{limits,input_credit_codepoints}' AS input_credit_codepoints,
    c.body #> '{limits,output_credit_samples}' AS output_credit_samples,
    c.body #>> '{session_command,voice_revision_id}' AS voice_revision_id,
    c.body #>> '{session_command,gateway_policy_digest}' AS gateway_policy_digest,
    c.body -> 'submit_command_digests' ->> l.stage_id AS command_digest
"""
_ADMISSION_JOINS = """
FROM speech_realtime_session_connections AS p
JOIN admission_attempts AS a
    ON a.operation_id = p.operation_id AND a.attempt_id = p.attempt_id
    AND a.request_digest = p.admission_request_digest AND a.service_class = 'realtime'
JOIN admission_leases AS l
    ON l.operation_id = a.operation_id AND l.attempt_id = a.attempt_id
JOIN admission_operations AS o
    ON o.operation_id = p.operation_id AND o.current_attempt_id = p.attempt_id
    AND o.workspace_id = a.workspace_id
JOIN coordination_jobs AS j
    ON j.job_id = p.operation_id AND j.operation_id = p.operation_id
    AND j.attempt_id = p.attempt_id AND j.request_digest = o.request_digest
CROSS JOIN LATERAL (SELECT CAST(o.request_document AS jsonb) AS body) AS c
"""
_ADMISSION_PROOF = """
WHERE o.request_digest = 'sha256:' || pg_catalog.encode(
    pg_catalog.sha256(pg_catalog.convert_to(o.request_document, 'UTF8')), 'hex'
)
  AND l.pool_id = 'tts-realtime'
  AND CAST(a.required_stage_ids AS jsonb) = pg_catalog.jsonb_build_array(l.stage_id)
  AND c.body ->> 'kind' = 'tts_realtime'
  AND c.body ->> 'deployment_id' = p.deployment_id
  AND c.body ->> 'workspace_id' = o.workspace_id
  AND c.body ->> 'session_id' = p.session_id
  AND c.body ->> 'connection_id' = p.connection_id
  AND c.body ->> 'stream_epoch' = CAST(p.stream_epoch AS text)
  AND c.body -> 'stage_roles' -> l.stage_id = '"tts_talker"'
  AND c.body #> '{session_command,output,encoding}' = '"pcm_s16le"'
  AND c.body #> '{session_command,output,channels}' = '1'
  AND pg_catalog.jsonb_typeof(c.body #> '{session_command,voice_revision_id}') = 'string'
  AND pg_catalog.jsonb_typeof(c.body #> '{session_command,gateway_policy_digest}') = 'string'
  AND pg_catalog.jsonb_typeof(c.body -> 'submit_command_digests' -> l.stage_id) = 'string'
"""

REALTIME_TTS_PROFILE_DDL = (
    f"CREATE VIEW {REALTIME_TTS_PROFILE_VIEW} WITH (security_barrier = true) AS\n"
    + _PROFILE_COLUMNS
    + _ADMISSION_JOINS
    + _ADMISSION_PROOF
)
REALTIME_QUALIFICATION_SCOPE_SQL = (
    f"pg_catalog.starts_with(p.deployment_id, '{QUALIFICATION_REALTIME_DEPLOYMENT_PREFIX}')"
)
_TERMINAL_TEXT_KINDS_SQL = "\n        ".join(
    f"WHEN '{mode}' THEN '{event}'"
    for mode, event in QUALIFICATION_REALTIME_TERMINAL_EVENTS.items()
)

REALTIME_TTS_QUALIFICATION_PROFILE_DDL = f"""
CREATE OR REPLACE VIEW {REALTIME_TTS_QUALIFICATION_PROFILE_VIEW} WITH (security_barrier = true) AS
{_PROFILE_COLUMNS.rstrip()},
    q.intent -> 'text_event_digests' AS text_event_digests,
    CASE q.intent ->> 'mode'
        {_TERMINAL_TEXT_KINDS_SQL}
    END AS terminal_text_kind
{_ADMISSION_JOINS}
JOIN speech_builtin_voice_probe_admissions AS r
    ON r.operation_id = p.operation_id AND r.attempt_id = p.attempt_id
    AND r.request_digest = p.admission_request_digest
JOIN speech_builtin_voice_probe_authorizations AS q ON q.authorization_id = r.authorization_id
CROSS JOIN speech_publication_installation AS i
{_ADMISSION_PROOF}
  AND {REALTIME_QUALIFICATION_SCOPE_SQL}
  AND o.initial_attempt_id = p.attempt_id
  AND NOT EXISTS (
      SELECT 1 FROM admission_leases AS other
      WHERE other.operation_id = a.operation_id AND other.attempt_id = a.attempt_id
        AND other.lease_id <> l.lease_id
  )
  AND i.singleton IS TRUE
  AND q.intent ->> 'purpose' = 'builtin_voice_realtime_qualification'
  AND q.intent ->> 'authorization_id' = q.authorization_id
  AND q.intent ->> 'source_approval_id' = q.source_approval_id
  AND q.intent ->> 'voice_id' = q.voice_id
  AND q.intent ->> 'operation_id' = p.operation_id
  AND q.intent ->> 'attempt_id' = p.attempt_id
  AND q.intent ->> 'deployment_id' = p.deployment_id
  AND q.intent ->> 'workspace_id' = o.workspace_id
  AND q.intent ->> 'session_id' = p.session_id
  AND q.intent ->> 'connection_id' = p.connection_id
  AND q.intent -> 'fencing_token' = pg_catalog.to_jsonb(l.fencing_token)
  AND q.intent ->> 'binding_revision_id' = a.binding_revision_id
  AND q.intent ->> 'manifest_id' = a.manifest_id
  AND q.intent ->> 'policy_revision_id' = a.policy_revision_id
  AND q.intent ->> 'host_node_id' = l.host_node_id
  AND q.intent ->> 'gateway_id' = l.gateway_id
  AND q.intent ->> 'instance_id' = l.instance_id
  AND q.intent -> 'instance_generation' = pg_catalog.to_jsonb(l.instance_generation)
  AND q.intent ->> 'voice_revision_id' = c.body #>> '{{session_command,voice_revision_id}}'
  AND q.intent ->> 'gateway_policy_digest' = c.body #>> '{{session_command,gateway_policy_digest}}'
  AND q.intent ->> 'database' = pg_catalog.current_database()
  AND q.intent ->> 'schema' = pg_catalog.current_schema()
  AND q.intent ->> 'installation_id' = CAST(i.installation_id AS text)
"""


def _profile_grant(schema: str, role: str, view: str, columns: tuple[str, ...]) -> str:
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        sql.SQL("GRANT SELECT ({}) ON {} TO {}")
        .format(
            sql.SQL(", ").join(sql.Identifier(column) for column in columns),
            sql.Identifier(schema, view),
            sql.Identifier(role),
        )
        .as_string()
    )


def realtime_tts_profile_grants(schema: str, role: str) -> tuple[str, ...]:
    """Expose only the selected bounds, voice identity and original command digest."""
    return (_profile_grant(schema, role, REALTIME_TTS_PROFILE_VIEW, _COLUMNS),)


def realtime_tts_qualification_profile_grants(schema: str, role: str) -> tuple[str, ...]:
    """Allow the Gateway writer to see the two authorized text digests and terminal kind."""
    return (
        _profile_grant(
            schema,
            role,
            REALTIME_TTS_QUALIFICATION_PROFILE_VIEW,
            REALTIME_TTS_QUALIFICATION_PROFILE_COLUMNS,
        ),
    )
