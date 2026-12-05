"""Read surfaces for evidence-backed managed PCM qualification."""

from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_portable_sql.vendor import sql

PCM_OBSERVATIONS = "speech_builtin_voice_realtime_probe_observations"
PCM_OBSERVATION_COLUMNS = (
    "authorization_id",
    "mode",
    "submit_intent_id",
    "evidence",
    "evidence_digest",
    "recorded_at_us",
)

_ORIGINAL_PCM_STOP_COLUMNS = {
    "submit_intents": (
        "s",
        (
            "lease_id",
            "execution_state",
            "cleanup_state",
            "terminated_at_us",
            "sample_rate_hz",
            "generated_pcm_samples",
            "hard_output_ceiling_samples",
        ),
    ),
    "admission_leases": ("l", ("lease_state", "cleanup_state", "budget_released_at_us")),
    "execution_stop_evidence": (
        "e",
        (
            "evidence_kind",
            "evidence_digest",
            "execution_stopped",
            "resources_released",
            "observed_at_us",
        ),
    ),
}
ORIGINAL_PCM_STOP_COLUMNS = ", ".join(
    f"{alias}.{column}" + (" AS lease_cleanup" if (alias, column) == ("l", "cleanup_state") else "")
    for alias, columns in _ORIGINAL_PCM_STOP_COLUMNS.values()
    for column in columns
)
ORIGINAL_PCM_STOP_FROM = (
    "submit_intents s JOIN admission_leases l ON l.lease_id=s.lease_id "
    "AND l.operation_id=s.operation_id AND l.attempt_id=s.attempt_id "
    "JOIN execution_stop_evidence e ON e.submit_intent_id=s.submit_intent_id "
)
ORIGINAL_PCM_STOP_READ = {
    "submit_intents": {"submit_intent_id", "operation_id", "attempt_id"},
    "admission_leases": {"lease_id", "operation_id", "attempt_id"},
    "execution_stop_evidence": {"submit_intent_id"},
}
for _table, (_, _columns) in _ORIGINAL_PCM_STOP_COLUMNS.items():
    ORIGINAL_PCM_STOP_READ[_table].update(_columns)

MANAGED_PCM_READ_COLUMNS = {
    **{table: frozenset(columns) for table, columns in ORIGINAL_PCM_STOP_READ.items()},
    "speech_builtin_voice_probe_authorizations": frozenset(
        {"authorization_id", "source_approval_id", "voice_id", "intent"}
    ),
    "speech_builtin_voice_probe_admissions": frozenset(
        {"authorization_id", "operation_id", "attempt_id"}
    ),
    "speech_publication_installation": frozenset({"installation_id", "singleton"}),
    PCM_OBSERVATIONS: frozenset(PCM_OBSERVATION_COLUMNS),
    "submit_intents": frozenset(ORIGINAL_PCM_STOP_READ["submit_intents"] | {"voice_revision_id"}),
    "admission_leases": frozenset(
        ORIGINAL_PCM_STOP_READ["admission_leases"]
        | {"instance_id", "instance_generation", "fencing_token"}
    ),
    "runtime_instance_heads": frozenset(
        {"instance_id", "current_generation", "current_stop_intent_id"}
    ),
    "engine_instances": frozenset(
        {
            "instance_id",
            "instance_generation",
            "instance_state",
            "pool_id",
            "host_node_id",
            "gateway_id",
            "binding_revision_id",
            "manifest_id",
            "approved_template_id",
            "config_digest",
            "last_fencing_token",
            "base_budget_kind",
            "management_mode",
            "loading_policy",
        }
    ),
    "resource_pools": frozenset(
        {"pool_id", "pool_state", "owner_id", "owner_state", "fencing_token", "owner_expires_at_us"}
    ),
}


def managed_pcm_reader_grants(schema: str, role: str) -> tuple[str, ...]:
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    return tuple(
        sql.SQL("GRANT SELECT ({}) ON {} TO {}")
        .format(
            sql.SQL(", ").join(sql.Identifier(column) for column in sorted(columns)),
            sql.Identifier(schema, table),
            sql.Identifier(role),
        )
        .as_string()
        for table, columns in MANAGED_PCM_READ_COLUMNS.items()
    )
