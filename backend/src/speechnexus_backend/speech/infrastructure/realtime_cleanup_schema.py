"""PostgreSQL grant declarations for realtime closure settlement."""

from collections.abc import Mapping

from speechnexus_backend.speech.infrastructure.execution_release_schema import RELEASE_GUARD_VIEW
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.quarantine_release_schema import (
    FULL_READ,
    READ_COLUMNS,
    TABLE,
    UPDATE_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_deferred_tts_sql import (
    DEFERRED_TTS,
    DEFERRED_TTS_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import _SESSION_COLUMNS
from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TTS_CANCELLATION_COLUMNS,
    TTS_CANCELLATIONS,
)
from speechnexus_portable_sql.vendor import sql

_SESSIONS = "speech_realtime_sessions"
_CONNECTIONS = "speech_realtime_session_connections"
_CLOSURES = "speech_realtime_session_closures"

_RELEASE_PROJECTIONS = FULL_READ - {TABLE, "execution_stop_evidence"}
CLEANUP_FULL_READ = _RELEASE_PROJECTIONS | {_CONNECTIONS, _CLOSURES}
CLEANUP_READ_COLUMNS = {
    _SESSIONS: frozenset(_SESSION_COLUMNS.split(", ")),
    DEFERRED_TTS: frozenset(DEFERRED_TTS_COLUMNS),
    TTS_CANCELLATIONS: frozenset(TTS_CANCELLATION_COLUMNS),
    "resource_pools": READ_COLUMNS["resource_pools"],
    "submit_intents": frozenset(
        {
            "submit_intent_id",
            "lease_id",
            "operation_id",
            "attempt_id",
            "execution_state",
            "cleanup_state",
            "version",
        }
    ),
    RELEASE_GUARD_VIEW: frozenset({"submit_intent_id", "no_dispatch_metadata_absent"}),
    "execution_stop_evidence": frozenset(
        {
            "evidence_id",
            "submit_intent_id",
            "evidence_kind",
            "evidence_digest",
            "observed_at_us",
            "execution_stopped",
            "resources_released",
        }
    ),
}
CLEANUP_INSERT_COLUMNS = {
    _CLOSURES: frozenset(
        {"deployment_id", "session_id", "close_mode", "close_source", "requested_at"}
    ),
}
CLEANUP_UPDATE_COLUMNS = {
    **{table: UPDATE_COLUMNS[table] for table in _RELEASE_PROJECTIONS | {"resource_pools"}},
    # SELECT FOR UPDATE requires an UPDATE grant even when the transaction only locks.
    _SESSIONS: frozenset({"closed_at"}),
    "submit_intents": frozenset({"version"}),
    _CLOSURES: frozenset({"close_mode", "close_source", "settled_at"}),
}
_COLUMN_GRANTS = {
    "SELECT": CLEANUP_READ_COLUMNS,
    "INSERT": CLEANUP_INSERT_COLUMNS,
    "UPDATE": CLEANUP_UPDATE_COLUMNS,
}
CLEANUP_TABLES = tuple(sorted(CLEANUP_FULL_READ.union(*_COLUMN_GRANTS.values())))


def realtime_cleanup_grants(schema: str, role: str) -> tuple[str, ...]:
    """Return the migration owner's grants for a dedicated non-owner login."""
    return realtime_role_grants(schema, role, CLEANUP_TABLES, CLEANUP_FULL_READ, _COLUMN_GRANTS)


def realtime_role_grants(
    schema: str,
    role: str,
    tables: tuple[str, ...],
    full_read: frozenset[str],
    column_grants: Mapping[str, Mapping[str, frozenset[str]]],
) -> tuple[str, ...]:
    schema, role = checked_sql_name(schema), checked_sql_name(role)
    grantee = sql.Identifier(role)
    grants = [sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), grantee)]
    for table in tables:
        relation = sql.Identifier(schema, table)
        if table in full_read:
            grants.append(sql.SQL("GRANT SELECT ON {} TO {}").format(relation, grantee))
        for privilege, declarations in column_grants.items():
            if table in declarations:
                columns = sql.SQL(", ").join(
                    sql.Identifier(name) for name in sorted(declarations[table])
                )
                grants.append(
                    sql.SQL("GRANT {} ({}) ON {} TO {}").format(
                        sql.SQL(privilege), columns, relation, grantee
                    )
                )
    return tuple(statement.as_string() for statement in grants)
