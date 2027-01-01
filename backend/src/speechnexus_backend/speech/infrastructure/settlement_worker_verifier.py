"""Shared least-privilege check for the settlement role.

Both settlement workers use the same deployment role. The role therefore holds
the union of their table privileges; each worker still verifies the complete
boundary so a missing grant fails startup instead of a scan failing silently.
"""

from __future__ import annotations

from speechnexus_backend.speech.infrastructure.asr_settlement_schema import (
    asr_settlement_worker_grants,
)
from speechnexus_backend.speech.infrastructure.binding_disable_targets_schema import (
    disable_settlement_grants,
)
from speechnexus_backend.speech.infrastructure.coordination_grants import DIMENSIONS
from speechnexus_backend.speech.infrastructure.coordination_keyed_lock_schema import (
    COORDINATION_KEYED_LOCK_TABLE,
    coordination_keyed_lock_grants,
    coordination_keyed_lock_privileges,
    require_coordination_keyed_lock_grants,
)
from speechnexus_backend.speech.infrastructure.execution_release_schema import RELEASE_GUARD_VIEW
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechConnection,
    SpeechPool,
)
from speechnexus_backend.speech.infrastructure.tts_settlement_schema import (
    tts_settlement_worker_grants,
)

_SETTLEMENT_FULL_READ = {
    "resource_pools",
    "workspace_quotas",
    "host_nodes",
    "engine_instances",
    "admission_attempts",
    "admission_leases",
}
_SETTLEMENT_READ = {
    RELEASE_GUARD_VIEW: {"submit_intent_id", "no_dispatch_metadata_absent"},
    "submit_intents": {
        "submit_intent_id",
        "lease_id",
        "operation_id",
        "attempt_id",
        "execution_state",
        "cleanup_state",
        "version",
    },
    "execution_stop_evidence": {
        "evidence_id",
        "submit_intent_id",
        "evidence_kind",
        "evidence_digest",
        "observed_at_us",
        "execution_stopped",
        "resources_released",
    },
}
_SETTLEMENT_UPDATE = {
    "resource_pools": {"version"},
    "workspace_quotas": {"held_attempts", "quarantined_attempts", "version"},
    "host_nodes": {"version"}
    | {f"{prefix}_{dimension}" for prefix in ("held", "quarantined") for dimension in DIMENSIONS},
    "engine_instances": {"held_slots", "quarantined_slots", "version"},
    "admission_attempts": {"quota_state", "version"},
    "admission_leases": {"lease_state", "cleanup_state", "budget_released_at_us", "version"},
    "submit_intents": {"version"},
}

OWNED_TABLES = frozenset(
    {"speech_tts_settlement", "speech_tts_cancellation", "speech_asr_settlement"}
)
UPDATE_COLUMNS = {
    "speech_tts_settlement": frozenset({"abort_reason", "next_check_at_us", "settled_at_us"}),
    "speech_asr_settlement": frozenset({"next_check_at_us", "settled_at_us"}),
}
INSERT_TABLES = frozenset({"speech_tts_cancellation"})

#: The keyed-lock surface this identity needs to open a cancellation transaction.
KEYED_LOCK_PRIVILEGES = coordination_keyed_lock_privileges()


def _verify_no_role_switch(connection: SpeechConnection, worker: str) -> None:
    version = connection.execute(
        "SELECT CAST(pg_catalog.current_setting('server_version_num') AS integer) AS version"
    ).fetchone()
    if version is None or version["version"] < 160000:
        raise ValueError(f"{worker} requires PostgreSQL 16 or newer")
    authority = connection.execute(
        "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_roles r "
        "WHERE r.rolname <> SESSION_USER "
        "AND pg_catalog.pg_has_role(SESSION_USER,r.oid,'SET')) AS can_switch, "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_roles r "
        "WHERE r.rolname IN (SESSION_USER,CURRENT_USER) AND "
        "(r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication "
        "OR r.rolbypassrls)) AS privileged, "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE r.rolname <> SESSION_USER "
        "AND pg_catalog.pg_has_role(SESSION_USER,r.oid,'MEMBER WITH ADMIN OPTION')) AS can_admin, "
        "EXISTS (SELECT 1 FROM pg_catalog.pg_roles r WHERE pg_catalog.left(r.rolname,3)='pg_' AND "
        "(pg_catalog.pg_has_role(SESSION_USER,r.oid,'USAGE') OR "
        "pg_catalog.pg_has_role(CURRENT_USER,r.oid,'USAGE'))) AS predefined"
    ).fetchone()
    if authority is None or any(
        authority.get(key) is not False
        for key in ("can_switch", "privileged", "can_admin", "predefined")
    ):
        raise ValueError(
            f"{worker} requires a restricted identity without SET ROLE, role administration "
            "or predefined capabilities"
        )


def settlement_worker_grants(schema: str, role: str) -> tuple[str, ...]:
    """The one grant set both settlement workers verify at startup."""
    return (
        *disable_settlement_grants(schema, role),
        *tts_settlement_worker_grants(schema, role),
        *asr_settlement_worker_grants(schema, role),
        *coordination_keyed_lock_grants(schema, role),
    )


def verify_settlement_worker(pool: SpeechPool, schema: str, *, label: str) -> None:
    """Require a non-owner principal and the complete shared worker boundary."""
    with pool.connection(timeout=3) as conn:
        conn.execute("SET LOCAL statement_timeout='3s'")
        _verify_no_role_switch(conn, label)
        row = conn.execute(
            "SELECT CURRENT_USER AS role, current_schema() AS schema, "
            "pg_catalog.has_schema_privilege(CURRENT_USER,?,'CREATE') AS creates, "
            "EXISTS (SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON c.relnamespace=n.oid WHERE n.nspname=? "
            "AND pg_catalog.pg_has_role(CURRENT_USER,c.relowner,'MEMBER')) AS owns",
            (schema, schema),
        ).fetchone()
        if row is None or row["schema"] != schema or row["creates"] or row["owns"]:
            raise ValueError(f"{label} requires a restricted non-owner identity")
        rows = conn.execute(
            "SELECT c.relname, a.attname, "
            "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'SELECT') AS rd, "
            "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'UPDATE') AS upd, "
            "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'INSERT') AS ins, "
            "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'REFERENCES') AS ref, "
            "pg_catalog.has_table_privilege(CURRENT_USER,c.oid,'DELETE,TRUNCATE,TRIGGER') "
            "AS destructive "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 "
            "AND NOT a.attisdropped WHERE n.nspname=? AND c.relkind IN ('r','p','v','m')",
            (schema,),
        ).fetchall()
        for column in rows:
            table, name = column["relname"], column["attname"]
            keyed_lock = table == COORDINATION_KEYED_LOCK_TABLE
            can_read = (
                table in _SETTLEMENT_FULL_READ
                or name in _SETTLEMENT_READ.get(table, set())
                or table in OWNED_TABLES
                or (keyed_lock and name in KEYED_LOCK_PRIVILEGES["SELECT"])
            )
            can_update = (
                name in _SETTLEMENT_UPDATE.get(table, set())
                or name in UPDATE_COLUMNS.get(table, frozenset())
                or (keyed_lock and name in KEYED_LOCK_PRIVILEGES["UPDATE"])
            )
            can_insert = table in INSERT_TABLES or (
                keyed_lock and name in KEYED_LOCK_PRIVILEGES["INSERT"]
            )
            if (
                bool(column["rd"]) != can_read
                or bool(column["upd"]) != can_update
                or bool(column["ins"]) != can_insert
                or column["ref"]
                or column["destructive"]
            ):
                raise ValueError(f"{label} privileges exceed or miss the worker boundary")
        for table, privilege in (
            ("speech_tts_settlement", "SELECT"),
            ("speech_tts_cancellation", "SELECT,INSERT"),
            ("speech_asr_settlement", "SELECT"),
        ):
            result = conn.execute(
                "SELECT pg_catalog.has_table_privilege(CURRENT_USER,?,?) AS allowed",
                (f"{schema}.{table}", privilege),
            ).fetchone()
            if result is None or not result["allowed"]:
                raise ValueError(f"{label} privileges are incomplete")
        for table, columns in UPDATE_COLUMNS.items():
            for update_column in columns:
                result = conn.execute(
                    "SELECT pg_catalog.has_column_privilege(CURRENT_USER,?,?,'UPDATE') AS allowed",
                    (f"{schema}.{table}", update_column),
                ).fetchone()
                if result is None or not result["allowed"]:
                    raise ValueError(f"{label} privileges are incomplete")
        require_coordination_keyed_lock_grants(conn, schema, subject=label)
