"""Least-privilege PostgreSQL grants for sessions and complete realtime admission."""

from speechnexus_backend.speech.infrastructure.builtin_voice_qualification import (
    BUILTIN_VOICE_ADMISSION_READ_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.coordination_keyed_lock_schema import (
    COORDINATION_KEYED_LOCK_TABLE,
    coordination_keyed_lock_privileges,
)
from speechnexus_backend.speech.infrastructure.public_job_admission_grants import (
    ADMISSION_TRANSACTION_READ,
    admission_transaction_writes,
)
from speechnexus_backend.speech.infrastructure.readiness_renewal_schema import (
    READINESS_RENEWAL_READ_COLUMNS,
    READINESS_RENEWAL_TABLE,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    CLEANUP_INSERT_COLUMNS,
    CLEANUP_UPDATE_COLUMNS,
    realtime_role_grants,
)
from speechnexus_backend.speech.infrastructure.realtime_deferred_tts_sql import (
    DEFERRED_TTS,
    DEFERRED_TTS_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_operation_sql import OPERATION_READ_COLUMNS
from speechnexus_backend.speech.infrastructure.realtime_pcm_observation_schema import (
    MANAGED_PCM_READ_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    _SESSION_COLUMNS,
    SESSION_CONNECTION_COLUMNS,
    SESSION_CREATE_COLUMNS,
    SESSION_RECEIPT_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_tts_cancellation_sql import (
    TTS_CANCELLATION_COLUMNS,
    TTS_CANCELLATION_RECEIPT_COLUMNS,
    TTS_CANCELLATION_RECEIPTS,
    TTS_CANCELLATIONS,
)
from speechnexus_backend.speech.infrastructure.tts_slot_queue import (
    ELIGIBLE_TTS_SLOT_WAITERS,
    TTS_SLOT_ELIGIBLE_COLUMNS,
    TTS_SLOT_FILE_COLUMNS,
    TTS_SLOT_REALTIME_COLUMNS,
    TTS_SLOT_SELECT_COLUMNS,
    TTS_SLOT_WAITERS,
)

_SESSIONS = "speech_realtime_sessions"
_RECEIPTS = "speech_realtime_session_receipts"
_CONNECTIONS = "speech_realtime_session_connections"
_CLOSURES = "speech_realtime_session_closures"

SESSION_FULL_READ = frozenset(
    (
        *ADMISSION_TRANSACTION_READ,
        "speech_workspaces",
        "speech_publications",
        "speech_publication_heads",
        "speech_publication_retirements",
        "speech_binding_revisions",
        "speech_published_binding_revisions",
        "speech_binding_publication_evidence",
        "speech_catalog_state",
        "speech_profile_publications",
        "speech_profile_revisions",
        _RECEIPTS,
        _CONNECTIONS,
        _CLOSURES,
    )
)
_key_lock = coordination_keyed_lock_privileges()
_admission_insert, _admission_update = admission_transaction_writes()
SESSION_CORE_READ_COLUMNS = {
    **OPERATION_READ_COLUMNS,
    **BUILTIN_VOICE_ADMISSION_READ_COLUMNS,
    _SESSIONS: frozenset(_SESSION_COLUMNS.split(", ")),
    COORDINATION_KEYED_LOCK_TABLE: frozenset(_key_lock["SELECT"]),
    READINESS_RENEWAL_TABLE: frozenset(READINESS_RENEWAL_READ_COLUMNS),
    TTS_CANCELLATIONS: frozenset(TTS_CANCELLATION_COLUMNS),
    TTS_CANCELLATION_RECEIPTS: frozenset(TTS_CANCELLATION_RECEIPT_COLUMNS),
}
for _relation, _columns in MANAGED_PCM_READ_COLUMNS.items():
    SESSION_CORE_READ_COLUMNS[_relation] = (
        SESSION_CORE_READ_COLUMNS.get(_relation, frozenset()) | _columns
    )

SESSION_CORE_INSERT_COLUMNS = {
    **{table: frozenset(columns) for table, columns in _admission_insert.items()},
    COORDINATION_KEYED_LOCK_TABLE: frozenset(_key_lock["INSERT"]),
    _SESSIONS: frozenset(SESSION_CREATE_COLUMNS),
    _RECEIPTS: frozenset(SESSION_RECEIPT_COLUMNS),
    _CONNECTIONS: frozenset(SESSION_CONNECTION_COLUMNS),
    _CLOSURES: CLEANUP_INSERT_COLUMNS[_CLOSURES],
    TTS_CANCELLATIONS: frozenset(TTS_CANCELLATION_COLUMNS),
    TTS_CANCELLATION_RECEIPTS: frozenset(TTS_CANCELLATION_RECEIPT_COLUMNS),
}
SESSION_READ_COLUMNS = {
    **SESSION_CORE_READ_COLUMNS,
    DEFERRED_TTS: frozenset(DEFERRED_TTS_COLUMNS),
    TTS_SLOT_WAITERS: frozenset(TTS_SLOT_SELECT_COLUMNS),
    ELIGIBLE_TTS_SLOT_WAITERS: frozenset(TTS_SLOT_ELIGIBLE_COLUMNS),
}
SESSION_INSERT_COLUMNS = {
    **SESSION_CORE_INSERT_COLUMNS,
    DEFERRED_TTS: frozenset(DEFERRED_TTS_COLUMNS),
    TTS_SLOT_WAITERS: frozenset((*TTS_SLOT_FILE_COLUMNS, *TTS_SLOT_REALTIME_COLUMNS)),
}
SESSION_UPDATE_COLUMNS = {
    **{
        table: frozenset(columns)
        for table, columns in _admission_update.items()
        if table != "admission_leases"
    },
    COORDINATION_KEYED_LOCK_TABLE: frozenset(_key_lock["UPDATE"]),
    "speech_workspaces": frozenset({"display_name"}),  # FOR UPDATE only
    _SESSIONS: CLEANUP_UPDATE_COLUMNS[_SESSIONS],
    _CLOSURES: CLEANUP_UPDATE_COLUMNS[_CLOSURES] - {"settled_at"},
}
_COLUMN_GRANTS = {
    "SELECT": SESSION_READ_COLUMNS,
    "INSERT": SESSION_INSERT_COLUMNS,
    "UPDATE": SESSION_UPDATE_COLUMNS,
}
SESSION_TABLES = tuple(sorted(SESSION_FULL_READ.union(*_COLUMN_GRANTS.values())))


def realtime_session_grants(schema: str, role: str) -> tuple[str, ...]:
    """Provision the non-owner login without giving it cleanup or Gateway authority."""
    return realtime_role_grants(schema, role, SESSION_TABLES, SESSION_FULL_READ, _COLUMN_GRANTS)
