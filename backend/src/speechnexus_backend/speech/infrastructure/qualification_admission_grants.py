"""Separate database roles for approving and executing bounded qualification probes."""

from speechnexus_backend.speech.infrastructure.coordination_keyed_lock_schema import (
    coordination_keyed_lock_grants,
)
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.readiness_renewal_grants import (
    readiness_renewal_reader_grant,
)
from speechnexus_backend.speech.infrastructure.readiness_void_schema import READINESS_VOID_TABLE
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import realtime_role_grants
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    PCM_OBSERVATION_COLUMNS as PCM_OBSERVATION_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    PCM_OBSERVATIONS as PCM_OBSERVATIONS,
)
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    managed_pcm_reader_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_session_grants import (
    SESSION_CORE_INSERT_COLUMNS,
    SESSION_CORE_READ_COLUMNS,
    SESSION_FULL_READ,
    SESSION_UPDATE_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_profile_schema import (
    REALTIME_TTS_QUALIFICATION_PROFILE_COLUMNS,
    REALTIME_TTS_QUALIFICATION_PROFILE_VIEW,
)
from speechnexus_backend.speech.infrastructure.tts_settlement_schema import (
    tts_settlement_writer_grants,
)


def qualification_readiness_reader_grants(schema: str, role: str) -> tuple[str, ...]:
    """Allow the issuer to read the same continuity and fencing as admission."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        readiness_renewal_reader_grant(schema, role),
        f"GRANT SELECT (instance_id, instance_generation, voided_at_us) "
        f'ON "{schema}".{READINESS_VOID_TABLE} TO "{role}"',
        f"GRANT SELECT (pool_id, pool_state, owner_state, fencing_token, owner_expires_at_us) "
        f'ON "{schema}".resource_pools TO "{role}"',
    )


def qualification_authorizer_grants(schema: str, role: str) -> tuple[str, ...]:
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f"GRANT SELECT, INSERT (authorization_id, source_approval_id, voice_id, intent) "
        f'ON "{schema}".speech_builtin_voice_probe_authorizations TO "{role}"',
        f'GRANT SELECT ON "{schema}".speech_builtin_voice_source_approvals, '
        f'"{schema}".speech_builtin_voice_source_revocations, '
        f'"{schema}".speech_publication_installation, '
        f'"{schema}".speech_binding_revisions, '
        f'"{schema}".speech_binding_publication_evidence, '
        f'"{schema}".speech_publications, '
        f'"{schema}".speech_publication_retirements, '
        f'"{schema}".runtime_instance_heads, '
        f'"{schema}".runtime_instance_intents, '
        f'"{schema}".engine_instances TO "{role}"',
        # PostgreSQL requires UPDATE privilege even for SELECT FOR UPDATE.
        f'GRANT UPDATE (version) ON "{schema}".runtime_instance_heads TO "{role}"',
        f'GRANT UPDATE (version) ON "{schema}".engine_instances TO "{role}"',
        f'GRANT SELECT ON "{schema}".speech_builtin_voice_probe_admissions, '
        f'"{schema}".admission_operations, "{schema}".admission_leases TO "{role}"',
        f"GRANT INSERT (probe_authorization_id, result_intent) "
        f'ON "{schema}".speech_builtin_voice_approvals TO "{role}"',
        f"GRANT SELECT (submit_intent_id,lease_id,voice_revision_id,execution_state,"
        f'generated_pcm_samples) ON "{schema}".submit_intents TO "{role}"',
        f"GRANT SELECT (submit_intent_id,evidence_kind,evidence_digest,execution_stopped,"
        f'resources_released,observed_at_us) ON "{schema}".execution_stop_evidence TO "{role}"',
        *qualification_readiness_reader_grants(schema, role),
        # Issuing a probe authorization first locks the binding row and then the voice
        # row (the publication path holds the same pair), so this identity takes the
        # keyed lock before it reads any of the authorities it cross-checks.
        *coordination_keyed_lock_grants(schema, role),
    )


def qualification_admission_grants(schema: str, role: str) -> tuple[str, ...]:
    """Supplement normal admission grants; never grant issuance privileges here."""
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return (
        *tts_settlement_writer_grants(schema, role),
        f'GRANT USAGE ON SCHEMA "{schema}" TO "{role}"',
        f'GRANT SELECT ON "{schema}".speech_builtin_voice_probe_authorizations TO "{role}"',
        f'GRANT SELECT, INSERT ON "{schema}".speech_builtin_voice_probe_admissions TO "{role}"',
        f'GRANT SELECT ON "{schema}".speech_builtin_voice_source_approvals, '
        f'"{schema}".speech_builtin_voice_source_revocations, '
        f'"{schema}".speech_binding_publication_evidence, '
        f'"{schema}".speech_binding_revisions TO "{role}"',
        f'GRANT SELECT ON "{schema}".speech_publications TO "{role}"',
        f'GRANT SELECT ON "{schema}".speech_publication_installation TO "{role}"',
        f"GRANT SELECT (submit_intent_id,lease_id,voice_revision_id,execution_state,"
        f"sample_rate_hz,generated_pcm_samples,hard_output_ceiling_samples) "
        f'ON "{schema}".submit_intents TO "{role}"',
        f"GRANT SELECT (submit_intent_id,evidence_kind,evidence_digest,execution_stopped,"
        f'resources_released,observed_at_us) ON "{schema}".execution_stop_evidence TO "{role}"',
    )


PROBE_FULL_READ = SESSION_FULL_READ | {
    "speech_builtin_voice_probe_authorizations",
    "speech_builtin_voice_probe_admissions",
    "speech_builtin_voice_source_approvals",
    "speech_builtin_voice_source_revocations",
    "speech_publication_installation",
}
PROBE_READ_COLUMNS = {
    **SESSION_CORE_READ_COLUMNS,
    "submit_intents": SESSION_CORE_READ_COLUMNS["submit_intents"]
    | {
        "operation_id",
        "attempt_id",
        "sample_rate_hz",
        "generated_pcm_samples",
        "hard_output_ceiling_samples",
    },
}
PROBE_INSERT_COLUMNS = {
    **SESSION_CORE_INSERT_COLUMNS,
    "speech_builtin_voice_probe_admissions": frozenset(
        {"authorization_id", "operation_id", "attempt_id", "request_digest"}
    ),
}
PROBE_UPDATE_COLUMNS = SESSION_UPDATE_COLUMNS
_PROBE_GRANTS = {
    "SELECT": PROBE_READ_COLUMNS,
    "INSERT": PROBE_INSERT_COLUMNS,
    "UPDATE": PROBE_UPDATE_COLUMNS,
}
PROBE_TABLES = tuple(sorted(PROBE_FULL_READ.union(*_PROBE_GRANTS.values())))


def realtime_qualification_probe_grants(schema: str, role: str) -> tuple[str, ...]:
    """Grant admission and verification to a dedicated private probe login."""
    return realtime_role_grants(schema, role, PROBE_TABLES, PROBE_FULL_READ, _PROBE_GRANTS)


_OBSERVER_COLUMNS = {
    "speech_builtin_voice_probe_authorizations": (
        "authorization_id",
        "source_approval_id",
        "voice_id",
        "intent",
    ),
    "speech_publication_installation": ("singleton", "installation_id"),
    "speech_builtin_voice_probe_admissions": (
        "authorization_id",
        "operation_id",
        "attempt_id",
        "request_digest",
    ),
    "speech_realtime_session_connections": (
        "operation_id",
        "attempt_id",
        "admission_request_digest",
        "deployment_id",
        "session_id",
        "connection_id",
        "stream_epoch",
    ),
    "speech_realtime_session_closures": ("deployment_id", "session_id", "close_mode", "settled_at"),
    "admission_leases": (
        "lease_id",
        "operation_id",
        "attempt_id",
        "cleanup_state",
        "lease_state",
        "budget_released_at_us",
    ),
    "gateway_realtime_tts_units": ("submit_intent_id", "stream_id", "stream_epoch", "start_sample"),
    "submit_intents": (
        "submit_intent_id",
        "lease_id",
        "operation_id",
        "attempt_id",
        "command_digest",
        "voice_revision_id",
        "execution_state",
        "cleanup_state",
        "terminated_at_us",
        "sample_rate_hz",
        "generated_pcm_samples",
        "hard_output_ceiling_samples",
    ),
    "execution_stop_evidence": (
        "submit_intent_id",
        "evidence_kind",
        "evidence_digest",
        "execution_stopped",
        "resources_released",
        "observed_at_us",
    ),
    PCM_OBSERVATIONS: PCM_OBSERVATION_COLUMNS,
    REALTIME_TTS_QUALIFICATION_PROFILE_VIEW: REALTIME_TTS_QUALIFICATION_PROFILE_COLUMNS,
}
OBSERVER_READ_COLUMNS = {table: frozenset(columns) for table, columns in _OBSERVER_COLUMNS.items()}
OBSERVER_INSERT_COLUMNS = {PCM_OBSERVATIONS: frozenset(PCM_OBSERVATION_COLUMNS)}
OBSERVER_TABLES = tuple(sorted(OBSERVER_READ_COLUMNS))


def realtime_qualification_observer_grants(schema: str, role: str) -> tuple[str, ...]:
    """Allow the trusted qualification writer to append its own observed PCM evidence."""
    return realtime_role_grants(
        schema,
        role,
        OBSERVER_TABLES,
        frozenset(),
        {"SELECT": OBSERVER_READ_COLUMNS, "INSERT": OBSERVER_INSERT_COLUMNS},
    )


def managed_realtime_pcm_approval_grants(schema: str, role: str) -> tuple[str, ...]:
    """Supplement the qualification issuer to verify originals without appending observations."""
    return (
        *realtime_role_grants(
            schema,
            role,
            OBSERVER_TABLES,
            frozenset(),
            {"SELECT": OBSERVER_READ_COLUMNS},
        ),
        *managed_pcm_reader_grants(schema, role),
    )
