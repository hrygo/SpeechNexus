"""Verify the declared PostgreSQL authority of realtime roles column by column."""

from collections.abc import Mapping

from speechnexus_backend.binding_disable_worker import _verify_no_role_switch
from speechnexus_backend.speech.infrastructure.job_schema import checked_sql_name
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechConnection, SpeechPool
from speechnexus_backend.speech.infrastructure.qualification_admission_grants import (
    OBSERVER_INSERT_COLUMNS,
    OBSERVER_READ_COLUMNS,
    OBSERVER_TABLES,
    PROBE_FULL_READ,
    PROBE_INSERT_COLUMNS,
    PROBE_READ_COLUMNS,
    PROBE_TABLES,
    PROBE_UPDATE_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.realtime_cleanup_schema import (
    CLEANUP_FULL_READ,
    CLEANUP_INSERT_COLUMNS,
    CLEANUP_READ_COLUMNS,
    CLEANUP_TABLES,
    CLEANUP_UPDATE_COLUMNS,
    realtime_cleanup_grants,
)
from speechnexus_backend.startup_privileges import (
    refuse_foreign_relation_privileges,
    refuse_schema_create,
    refuse_sequence_privileges,
    require_schema_usage,
)

__all__ = [
    "realtime_cleanup_grants",
    "verify_realtime_cleanup_role",
    "verify_realtime_qualification_observer_role",
    "verify_realtime_qualification_probe_role",
]


def _verify_non_owner(connection: SpeechConnection, schema: str, subject: str) -> None:
    _verify_no_role_switch(connection, subject)
    row = connection.execute(
        "SELECT SESSION_USER = CURRENT_USER "
        "AND NOT pg_catalog.pg_has_role(CURRENT_USER,d.datdba,'MEMBER') "
        "AND NOT pg_catalog.pg_has_role(CURRENT_USER,n.nspowner,'MEMBER') "
        "AND NOT EXISTS (SELECT 1 FROM pg_catalog.pg_class c WHERE c.relnamespace=n.oid "
        "AND pg_catalog.pg_has_role(CURRENT_USER,c.relowner,'MEMBER')) AS restricted "
        "FROM pg_catalog.pg_database d CROSS JOIN pg_catalog.pg_namespace n "
        "WHERE d.datname=CURRENT_DATABASE() AND n.nspname=?",
        (schema,),
    ).fetchone()
    if row is None or row["restricted"] is not True:
        raise ValueError(f"{subject} requires a restricted non-owner login")


def verify_realtime_role_grants(
    connection: SpeechConnection,
    schema: str,
    *,
    subject: str,
    declaration: str,
    tables: tuple[str, ...],
    full_read: frozenset[str],
    read: Mapping[str, frozenset[str]],
    insert: Mapping[str, frozenset[str]],
    update: Mapping[str, frozenset[str]],
) -> None:
    _verify_non_owner(connection, schema, subject)
    require_schema_usage(connection, None, schema, subject=subject)
    refuse_schema_create(connection, None, schema, subject=subject)
    refuse_foreign_relation_privileges(
        connection,
        None,
        schema,
        tables,
        subject=subject,
        declared_hint=declaration,
    )
    refuse_sequence_privileges(
        connection, None, schema, (), subject=subject, declared_hint=declaration
    )
    rows = connection.execute(
        "SELECT c.relname AS table_name, a.attname AS column_name, "
        "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'SELECT') AS rd, "
        "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'INSERT') AS ins, "
        "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'UPDATE') AS upd, "
        "pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,'REFERENCES') "
        "OR pg_catalog.has_table_privilege(CURRENT_USER,c.oid,'DELETE,TRUNCATE,TRIGGER') "
        "OR pg_catalog.has_column_privilege(CURRENT_USER,c.oid,a.attnum,"
        "'SELECT WITH GRANT OPTION,INSERT WITH GRANT OPTION,UPDATE WITH GRANT OPTION') "
        "AS forbidden FROM pg_catalog.pg_class c "
        "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
        "JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 "
        "AND NOT a.attisdropped WHERE n.nspname=? AND c.relkind IN ('r','p','v','m','f')",
        (schema,),
    ).fetchall()
    missing_tables = set(tables)
    missing_columns = {
        (table, column)
        for declarations in (read, insert, update)
        for table, columns in declarations.items()
        for column in columns
    }
    for row in rows:
        table, column = row["table_name"], row["column_name"]
        if (
            row["forbidden"]
            or row["rd"] != (table in full_read or column in read.get(table, ()))
            or row["ins"] != (column in insert.get(table, ()))
            or row["upd"] != (column in update.get(table, ()))
        ):
            raise ValueError(
                f"{subject} privileges do not match the declaration at {table}.{column}"
            )
        missing_tables.discard(table)
        missing_columns.discard((table, column))
    if missing_tables or missing_columns:
        missing = missing_tables | {f"{table}.{column}" for table, column in missing_columns}
        raise ValueError(f"{subject} schema is incomplete: {', '.join(sorted(missing))}")


def verify_realtime_cleanup_role(pool: SpeechPool, schema: str) -> None:
    """Reject a login whose effective authority differs from the declared grants."""
    checked_sql_name(schema)
    with pool.connection(timeout=3) as connection:
        connection.execute("SET LOCAL statement_timeout='3s'")
        verify_realtime_role_grants(
            connection,
            schema,
            subject="Realtime cleanup",
            declaration="realtime_cleanup_grants",
            tables=CLEANUP_TABLES,
            full_read=CLEANUP_FULL_READ,
            read=CLEANUP_READ_COLUMNS,
            insert=CLEANUP_INSERT_COLUMNS,
            update=CLEANUP_UPDATE_COLUMNS,
        )


def verify_realtime_qualification_probe_role(pool: SpeechPool, schema: str) -> None:
    checked_sql_name(schema)
    with pool.connection(timeout=3) as connection:
        connection.execute("SET LOCAL statement_timeout='3s'")
        verify_realtime_role_grants(
            connection,
            schema,
            subject="Realtime qualification probe",
            declaration="realtime_qualification_probe_grants",
            tables=PROBE_TABLES,
            full_read=PROBE_FULL_READ,
            read=PROBE_READ_COLUMNS,
            insert=PROBE_INSERT_COLUMNS,
            update=PROBE_UPDATE_COLUMNS,
        )


def verify_realtime_qualification_observer_role(pool: SpeechPool, schema: str) -> None:
    checked_sql_name(schema)
    with pool.connection(timeout=3) as connection:
        connection.execute("SET LOCAL statement_timeout='3s'")
        verify_realtime_role_grants(
            connection,
            schema,
            subject="Realtime qualification observer",
            declaration="realtime_qualification_observer_grants",
            tables=OBSERVER_TABLES,
            full_read=frozenset(),
            read=OBSERVER_READ_COLUMNS,
            insert=OBSERVER_INSERT_COLUMNS,
            update={},
        )
