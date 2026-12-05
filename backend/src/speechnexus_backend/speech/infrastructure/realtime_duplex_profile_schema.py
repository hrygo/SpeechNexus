"""Gateway media profiles over immutable realtime admission proofs."""

from speechnexus_backend.speech.domain.owners import REALTIME_ASR_POOL, REALTIME_TTS_POOL
from speechnexus_backend.speech.domain.realtime_sessions import REALTIME_DUPLEX_TASK_KIND
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    REALTIME_QUALIFICATION_SCOPE_SQL,
    REALTIME_TTS_PROFILE_DDL,
)

REALTIME_PCM_PROFILE_DDL = """
CREATE VIEW gateway_realtime_pcm_profiles WITH (security_barrier = true) AS
SELECT l.lease_id,
    c.body -> 'stage_roles' ->> l.stage_id AS stage_role,
    c.body #>> '{session_command,input,encoding}' AS encoding,
    c.body #> '{session_command,input,sample_rate_hz}' AS sample_rate_hz,
    c.body #> '{session_command,input,channels}' AS channels,
    c.body #> '{limits,input_credit_samples}' AS input_credit_samples,
    c.body #> '{limits,max_message_bytes}' AS max_message_bytes,
    c.body #> '{limits,max_input_chunk_ms}' AS max_input_chunk_ms,
    c.body #> '{limits,max_segment_ms}' AS max_segment_ms,
    c.body #> '{limits,max_session_duration_ms}' AS max_session_duration_ms
FROM speech_realtime_session_connections AS p
JOIN admission_attempts AS a
    ON a.operation_id = p.operation_id AND a.attempt_id = p.attempt_id
    AND a.request_digest = p.admission_request_digest
JOIN admission_leases AS l
    ON l.operation_id = a.operation_id AND l.attempt_id = a.attempt_id
JOIN admission_operations AS o
    ON o.operation_id = p.operation_id AND o.current_attempt_id = p.attempt_id
JOIN coordination_jobs AS j
    ON j.job_id = p.operation_id AND j.operation_id = p.operation_id
    AND j.attempt_id = p.attempt_id AND j.request_digest = o.request_digest
CROSS JOIN LATERAL (SELECT CAST(o.request_document AS jsonb) AS body) AS c
WHERE o.request_digest = 'sha256:' || pg_catalog.encode(
    pg_catalog.sha256(pg_catalog.convert_to(o.request_document, 'UTF8')), 'hex'
)
  AND c.body ->> 'kind' = 'asr_realtime'
  AND c.body ->> 'deployment_id' = p.deployment_id
  AND c.body ->> 'workspace_id' = o.workspace_id
  AND c.body ->> 'session_id' = p.session_id
  AND c.body ->> 'connection_id' = p.connection_id
  AND c.body ->> 'stream_epoch' = CAST(p.stream_epoch AS text)
  AND c.body -> 'stage_roles' -> l.stage_id IN ('"asr_preview"', '"asr_review"')
  AND c.body #> '{session_command,input,encoding}' = '"pcm_s16le"'
  AND pg_catalog.jsonb_typeof(c.body #> '{session_command,input,sample_rate_hz}') = 'number'
  AND pg_catalog.jsonb_typeof(c.body #> '{session_command,input,channels}') = 'number'
  AND pg_catalog.jsonb_typeof(c.body #> '{limits,input_credit_samples}') = 'number'
  AND pg_catalog.jsonb_typeof(c.body #> '{limits,max_message_bytes}') = 'number'
  AND pg_catalog.jsonb_typeof(c.body #> '{limits,max_input_chunk_ms}') = 'number'
  AND pg_catalog.jsonb_typeof(c.body #> '{limits,max_segment_ms}') = 'number'
  AND pg_catalog.jsonb_typeof(c.body #> '{limits,max_session_duration_ms}') = 'number'
"""


# This proof is shared by both projections. The stage map is compared with the
# whole original lease set, even when a Gateway asks for a single lease.
# Read the nested submit as json to hash its original canonical bytes. jsonb
# would reserialize the object and give it a different digest.
_DUPLEX_ADMISSION_PROOF = f"""
FROM speech_realtime_session_connections AS p
JOIN speech_realtime_sessions AS s
    ON s.deployment_id = p.deployment_id AND s.session_id = p.session_id
JOIN admission_attempts AS a
    ON a.operation_id = p.operation_id AND a.attempt_id = p.attempt_id
    AND a.request_digest = p.admission_request_digest AND a.service_class = 'realtime'
    AND a.workspace_id = s.workspace_id
JOIN admission_requests AS r
    ON r.operation_id = a.operation_id AND r.attempt_id = a.attempt_id
    AND r.request_digest = a.request_digest
JOIN admission_operations AS o
    ON o.operation_id = p.operation_id AND o.current_attempt_id = p.attempt_id
    AND o.initial_attempt_id = p.attempt_id AND o.workspace_id = a.workspace_id
JOIN coordination_jobs AS j
    ON j.job_id = p.operation_id AND j.operation_id = p.operation_id
    AND j.attempt_id = p.attempt_id AND j.request_digest = o.request_digest
JOIN admission_leases AS l
    ON l.operation_id = a.operation_id AND l.attempt_id = a.attempt_id
CROSS JOIN LATERAL (
    SELECT CAST(o.request_document AS jsonb) AS body, CAST(r.request_document AS jsonb) AS envelope
) AS c
CROSS JOIN LATERAL (
    SELECT c.body #> '{{session_command,components,asr}}' AS asr,
        c.body #> '{{session_command,components,tts}}' AS tts,
        c.body -> 'limits' AS limits
) AS profile
CROSS JOIN LATERAL (
    SELECT pg_catalog.jsonb_agg(g.stage_id ORDER BY g.stage_id COLLATE "C") AS stage_ids,
        pg_catalog.jsonb_object_agg(g.stage_id, mapped.value) AS stage_roles,
        pg_catalog.jsonb_agg(mapped.value ORDER BY mapped.value)
            FILTER (WHERE g.pool_id = '{REALTIME_ASR_POOL}') AS asr_roles,
        count(*) FILTER (WHERE g.pool_id = '{REALTIME_TTS_POOL}') AS talkers,
        min(g.stage_id) FILTER (WHERE g.pool_id = '{REALTIME_TTS_POOL}') AS talker_id,
        bool_and(COALESCE(
            (g.pool_id = '{REALTIME_ASR_POOL}'
                AND mapped.value IN ('"asr_preview"', '"asr_review"'))
            OR (g.pool_id = '{REALTIME_TTS_POOL}' AND mapped.value = '"tts_talker"'),
            false
        )) AS roles_match,
        pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
            'stage_id', g.stage_id, 'lease_id', g.lease_id, 'pool_id', g.pool_id,
            'host_node_id', g.host_node_id, 'gateway_id', g.gateway_id,
            'instance_id', g.instance_id, 'instance_generation', g.instance_generation,
            'reserved_slots', g.reserved_slots
        ) ORDER BY g.stage_id COLLATE "C") AS allocations
    FROM admission_leases AS g
    CROSS JOIN LATERAL (SELECT c.body -> 'stage_roles' -> g.stage_id AS value) AS mapped
    WHERE g.operation_id = a.operation_id AND g.attempt_id = a.attempt_id
) AS stages
CROSS JOIN LATERAL (
    SELECT CAST(o.request_document AS json) -> 'submit_commands' -> stages.talker_id AS document
) AS submit
WHERE c.body ->> 'kind' = '{REALTIME_DUPLEX_TASK_KIND}'
  AND o.request_digest = 'sha256:' || pg_catalog.encode(
      pg_catalog.sha256(pg_catalog.convert_to(o.request_document, 'UTF8')), 'hex'
  )
  AND r.request_digest = 'sha256:' || pg_catalog.encode(
      pg_catalog.sha256(pg_catalog.convert_to(r.request_document, 'UTF8')), 'hex'
  )
  AND c.body ->> 'deployment_id' = p.deployment_id
  AND c.body ->> 'workspace_id' = o.workspace_id
  AND c.body ->> 'session_id' = p.session_id
  AND c.body ->> 'connection_id' = p.connection_id
  AND c.body -> 'stream_epoch' = pg_catalog.to_jsonb(p.stream_epoch)
  AND c.body -> 'session_command' = s.command
  AND c.body -> 'effective_configuration' = s.effective_configuration
  AND profile.limits = s.limits
  AND c.body #>> '{{session_command,task_kind}}' = '{REALTIME_DUPLEX_TASK_KIND}'
  AND profile.asr ->> 'task_kind' = 'asr_realtime'
  AND profile.tts ->> 'task_kind' = 'tts_realtime'
  AND profile.asr ->> 'binding_revision_id' = a.binding_revision_id
  AND profile.asr ->> 'capacity_manifest_id' = a.manifest_id
  AND c.envelope #>> '{{identity,operation_id}}' = p.operation_id
  AND c.envelope #>> '{{identity,attempt_id}}' = p.attempt_id
  AND c.envelope #>> '{{job,job_id}}' = j.job_id
  AND stages.stage_ids = CAST(a.required_stage_ids AS jsonb)
  AND stages.stage_roles = c.body -> 'stage_roles'
  AND stages.roles_match
  AND stages.asr_roles IN ('["asr_review"]', '["asr_preview", "asr_review"]')
  AND stages.talkers = 1
  AND CASE WHEN pg_catalog.jsonb_typeof(profile.asr -> 'stage_roles') = 'array' THEN
      pg_catalog.jsonb_array_length(profile.asr -> 'stage_roles')
          = pg_catalog.jsonb_array_length(stages.asr_roles)
      AND profile.asr -> 'stage_roles' @> stages.asr_roles
      ELSE false END
  AND profile.tts -> 'stage_roles' = '["tts_talker"]'
  AND stages.allocations = (
      SELECT pg_catalog.jsonb_agg(
          CASE WHEN pg_catalog.jsonb_typeof(entry.value) = 'object'
               THEN entry.value - 'expected_instance_version' END
          ORDER BY (entry.value ->> 'stage_id') COLLATE "C"
      )
      FROM pg_catalog.jsonb_array_elements(
          CASE WHEN pg_catalog.jsonb_typeof(c.envelope -> 'stages') = 'array'
               THEN c.envelope -> 'stages' ELSE '[]' END
      ) AS entry(value)
  )
  AND CASE WHEN stages.talker_id IS NOT NULL THEN
      c.body -> 'submit_commands' = pg_catalog.jsonb_build_object(
          stages.talker_id, c.body -> 'submit_commands' -> stages.talker_id
      )
      AND pg_catalog.json_typeof(submit.document) = 'object'
      AND submit.document ->> 'kind' = 'tts'
      AND submit.document ->> 'task_kind' = 'tts_realtime'
      AND submit.document ->> 'stage_role' = 'tts_talker'
      AND submit.document #>> '{{text_stream,stream_id}}' = p.connection_id
      AND CAST(submit.document #> '{{text_stream,stream_epoch}}' AS jsonb)
          = pg_catalog.to_jsonb(p.stream_epoch)
      AND c.body -> 'submit_command_digests' = pg_catalog.jsonb_build_object(
          stages.talker_id, c.body -> 'submit_command_digests' -> stages.talker_id
      )
      AND c.body -> 'submit_command_digests' ->> stages.talker_id
          = 'sha256:' || pg_catalog.encode(
              pg_catalog.sha256(pg_catalog.convert_to(CAST(submit.document AS text), 'UTF8')), 'hex'
          )
      ELSE false END
"""

_DUAL_PCM_PROFILE = f"""
SELECT l.lease_id,
    c.body -> 'stage_roles' ->> l.stage_id AS stage_role,
    profile.asr #>> '{{input,encoding}}' AS encoding,
    profile.asr #> '{{input,sample_rate_hz}}' AS sample_rate_hz,
    profile.asr #> '{{input,channels}}' AS channels,
    profile.limits -> 'input_credit_samples' AS input_credit_samples,
    profile.limits -> 'max_message_bytes' AS max_message_bytes,
    profile.limits -> 'max_input_chunk_ms' AS max_input_chunk_ms,
    profile.limits -> 'max_segment_ms' AS max_segment_ms,
    profile.limits -> 'max_session_duration_ms' AS max_session_duration_ms
{_DUPLEX_ADMISSION_PROOF}
  AND l.pool_id = '{REALTIME_ASR_POOL}'
  AND profile.asr #> '{{input,encoding}}' = '"pcm_s16le"'
  AND pg_catalog.jsonb_typeof(profile.asr #> '{{input,sample_rate_hz}}') = 'number'
  AND pg_catalog.jsonb_typeof(profile.asr #> '{{input,channels}}') = 'number'
  AND pg_catalog.jsonb_typeof(profile.limits -> 'input_credit_samples') = 'number'
  AND pg_catalog.jsonb_typeof(profile.limits -> 'max_message_bytes') = 'number'
  AND pg_catalog.jsonb_typeof(profile.limits -> 'max_input_chunk_ms') = 'number'
  AND pg_catalog.jsonb_typeof(profile.limits -> 'max_segment_ms') = 'number'
  AND pg_catalog.jsonb_typeof(profile.limits -> 'max_session_duration_ms') = 'number'
"""

_DUAL_TTS_PROFILE = f"""
SELECT l.lease_id,
    profile.tts #> '{{output,sample_rate_hz}}' AS sample_rate_hz,
    profile.limits -> 'max_output_audio_ms' AS max_output_audio_ms,
    profile.limits -> 'max_message_bytes' AS max_message_bytes,
    profile.limits -> 'max_session_duration_ms' AS max_session_duration_ms,
    profile.limits -> 'input_credit_codepoints' AS input_credit_codepoints,
    profile.limits -> 'output_credit_samples' AS output_credit_samples,
    profile.tts ->> 'voice_revision_id' AS voice_revision_id,
    profile.tts ->> 'gateway_policy_digest' AS gateway_policy_digest,
    c.body -> 'submit_command_digests' ->> l.stage_id AS command_digest
{_DUPLEX_ADMISSION_PROOF}
  AND l.stage_id = stages.talker_id
  AND profile.tts #> '{{output,encoding}}' = '"pcm_s16le"'
  AND profile.tts #> '{{output,channels}}' = '1'
  AND pg_catalog.jsonb_typeof(profile.tts -> 'voice_revision_id') = 'string'
  AND pg_catalog.jsonb_typeof(profile.tts -> 'gateway_policy_digest') = 'string'
"""


def realtime_duplex_profile_ddl(
    *, include_duplex: bool, exclude_qualification_scope: bool = False
) -> tuple[str, str]:
    """Replace existing definitions in place so their column grants survive."""
    pcm = REALTIME_PCM_PROFILE_DDL.replace("CREATE VIEW ", "CREATE OR REPLACE VIEW ", 1)
    tts = REALTIME_TTS_PROFILE_DDL.replace("CREATE VIEW ", "CREATE OR REPLACE VIEW ", 1)
    scope = (
        f"\n  AND NOT {REALTIME_QUALIFICATION_SCOPE_SQL}\n" if exclude_qualification_scope else ""
    )
    pcm += scope
    tts += scope
    if include_duplex:
        return (
            pcm + "\nUNION ALL\n" + _DUAL_PCM_PROFILE + scope,
            tts + "\nUNION ALL\n" + _DUAL_TTS_PROFILE + scope,
        )
    return pcm, tts
