"""Owned binding writer lifetime; startup verifies but never provisions authority."""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable

from pydantic import SecretStr

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.runtimes.startup_privileges import (
    refuse_column_privileges,
    refuse_foreign_relation_privileges,
    refuse_table_privileges,
    require_schema_usage,
)
from speechnexus_backend.speech.infrastructure.binding_admin_reader_postgres import (
    PostgresBindingAdminReader,
)
from speechnexus_backend.speech.infrastructure.binding_defaults_postgres import (
    PostgresBindingDefaults,
)
from speechnexus_backend.speech.infrastructure.binding_defaults_schema import TABLE
from speechnexus_backend.speech.infrastructure.binding_drafts_postgres import PostgresBindingDrafts
from speechnexus_backend.speech.infrastructure.binding_lifecycle_postgres import (
    PostgresBindingLifecycle,
)
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_schema import (
    ADMIN_READER_TABLES as _ADMIN_READER_TABLES,
)
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_schema import (
    TABLE as _EVIDENCE_TABLE,
)
from speechnexus_backend.speech.infrastructure.catalog_revision_schema import (
    RETIREMENT_TABLE,
    STATE_TABLE,
)
from speechnexus_backend.speech.infrastructure.coordination_keyed_lock_schema import (
    COORDINATION_KEYED_LOCK_TABLE,
    require_coordination_keyed_lock_grants,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechConnection,
    SpeechPool,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.publication_lifecycle_schema import (
    DISABLE_INTENT_TABLE,
    EVENT_TABLE,
    HEAD_TABLE,
)
from speechnexus_backend.speech.infrastructure.publications_postgres import PostgresPublications
from speechnexus_backend.speech.infrastructure.voice_activations_postgres import (
    PostgresVoiceActivations,
)
from speechnexus_backend.speech.infrastructure.voice_retirements_postgres import (
    PostgresVoiceRetirements,
)


class _PoolDiagnostics(logging.Filter):
    def __init__(self, name: str) -> None:
        super().__init__()
        self._pool_name = name

    def filter(self, record: logging.LogRecord) -> bool:
        if self._pool_name in record.getMessage():
            record.msg, record.args = "Binding database connection unavailable", ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


_BINDING_TABLES = (
    "speech_binding_families",
    "speech_binding_revisions",
    "speech_binding_commands",
)


class _BindingRuntime[T]:
    def __init__(
        self,
        settings: Settings,
        writer_url: SecretStr | None,
        tables: tuple[str, ...],
        new_provider: Callable[[SpeechPool, float], T],
    ) -> None:
        if writer_url is None or settings.process_role != "api":
            raise ValueError("Configure an explicit API binding writer identity")
        self._settings = settings
        self._writer_url, self._tables, self._new_provider = writer_url, tables, new_provider
        self._pool: SpeechPool | None = None
        self.provider: T | None = None
        # Only this object's connection-pool lifetime is protected here. Binding
        # allocation/idempotency are coordinated by the existing PG transactions.
        self._lifetime = threading.Lock()
        self._diagnostics: _PoolDiagnostics | None = None

    def open(self) -> None:
        with self._lifetime:
            if self.provider is not None:
                raise ValueError("Binding writer is already open")
            secret = self._writer_url
            pool_name = "speech-binding-" + uuid.uuid4().hex
            diagnostic = _PoolDiagnostics(pool_name)
            logger = logging.getLogger("psycopg.pool")
            logger.addFilter(diagnostic)
            self._pool, self._diagnostics = None, diagnostic
            try:
                pool = speech_pool(
                    secret.get_secret_value(),
                    schema=self._settings.database_schema,
                    max_size=self._settings.binding_receive_concurrency,
                    name=pool_name,
                )
                self._pool = pool
                pool.open()
                self._verify_principal(pool)
                self.provider = self._new_provider(
                    pool, self._settings.binding_transaction_timeout_seconds
                )
            except BaseException as error:
                try:
                    if self._pool is not None:
                        self._pool.close()
                finally:
                    logger.removeFilter(diagnostic)
                    self._diagnostics = None
                if not isinstance(error, Exception):
                    raise
                raise ValueError(
                    "Binding writer startup rejected; verify migration and minimum role"
                ) from None

    def _verify_principal(self, pool: SpeechPool) -> None:
        with pool.connection(timeout=3) as connection:
            connection.execute("SET LOCAL statement_timeout='3s'")
            identities = connection.execute(
                "SELECT SESSION_USER AS login, CURRENT_USER AS effective"
            ).fetchone()
            if identities is None:
                raise ValueError("Binding writer identity is unavailable")
            # A startup role can hide the login's authority. RESET ROLE restores
            # that startup role, not necessarily the login. Inspect both names
            # directly without changing any connection role or server grants.
            for role in dict.fromkeys((identities["login"], identities["effective"])):
                self._verify_role(connection, role)

    def _verify_role(self, connection: SpeechConnection, role: str) -> None:
        schema = self._settings.database_schema
        subject = "Binding writer"
        row = connection.execute(
            "SELECT r.rolsuper OR pg_catalog.has_schema_privilege(CAST(? AS name),?,'CREATE') "
            "OR pg_catalog.pg_has_role(CAST(? AS name),d.datdba,'MEMBER') OR EXISTS ("
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname=? "
            "AND pg_catalog.pg_has_role(CAST(? AS name),c.relowner,'MEMBER')) AS forbidden "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "WHERE r.rolname=? AND d.datname=CURRENT_DATABASE()",
            (role, schema, role, schema, role, role),
        ).fetchone()
        if row is None or row["forbidden"]:
            raise ValueError(
                "Binding writer requires a non-owner runtime identity; use a role that owns "
                "no speech table and holds no schema CREATE grant"
            )
        require_schema_usage(connection, role, schema, subject=subject)
        refuse_foreign_relation_privileges(
            connection,
            role,
            schema,
            self._tables,
            subject=subject,
            declared_hint="the binding writer table set",
        )
        for table in self._tables:
            qualified = f"{schema}.{table}"
            readable = connection.execute(
                "SELECT pg_catalog.has_table_privilege(CAST(? AS name),?,'SELECT') AS held",
                (role, qualified),
            ).fetchone()
            if readable is None or not readable["held"]:
                raise ValueError(
                    f"{subject} lacks SELECT on {table}; grant SELECT on that table "
                    "or correct the configured schema"
                )
            writable = connection.execute(
                "SELECT pg_catalog.has_table_privilege(CAST(? AS name),?,'INSERT') AS held",
                (role, qualified),
            ).fetchone()
            if writable is None or not writable["held"]:
                raise ValueError(
                    f"{subject} lacks INSERT on {table}; grant INSERT on that table "
                    "or correct the configured schema"
                )
            refuse_table_privileges(
                connection,
                role,
                qualified,
                table,
                ("DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
                subject=subject,
            )
            # A column REFERENCES grant is invisible to the table-level check and
            # still lets the role pin rows as a foreign-key target (#561).
            refuse_column_privileges(
                connection, role, qualified, table, ("REFERENCES",), subject=subject
            )
            mutable = {"latest_revision"} if table == "speech_binding_families" else set()
            columns = connection.execute(
                "SELECT column_name, pg_catalog.has_column_privilege(CAST(? AS name),?,column_name,"
                "'UPDATE') AS updatable FROM information_schema.columns "
                "WHERE table_schema=? AND table_name=?",
                (role, qualified, schema, table),
            ).fetchall()
            if not columns or {c["column_name"] for c in columns if c["updatable"]} != mutable:
                raise ValueError(
                    f"{subject} UPDATE columns do not match the port on {table}; "
                    "revoke the extra column UPDATE grant"
                )

    def close(self) -> None:
        with self._lifetime:
            self.provider = None
            try:
                if self._pool is not None:
                    self._pool.close()
            finally:
                if self._diagnostics is not None:
                    logging.getLogger("psycopg.pool").removeFilter(self._diagnostics)
                    self._diagnostics = None


class BindingRuntime(_BindingRuntime[PostgresBindingDrafts]):
    def __init__(self, settings: Settings) -> None:
        super().__init__(
            settings,
            settings.binding_writer_database_url,
            _BINDING_TABLES,
            lambda pool, seconds: PostgresBindingDrafts(pool, timeout_seconds=seconds),
        )


class BindingDefaultsRuntime(_BindingRuntime[PostgresBindingDefaults]):
    def __init__(self, settings: Settings) -> None:
        super().__init__(
            settings,
            settings.binding_defaults_writer_database_url,
            (*_BINDING_TABLES, TABLE),
            lambda pool, seconds: PostgresBindingDefaults(pool, timeout_seconds=seconds),
        )


class BindingAdminReaderRuntime:
    """Read-only admin GET projection; startup verifies, never provisions, authority."""

    def __init__(self, settings: Settings) -> None:
        if settings.binding_admin_reader_database_url is None or settings.process_role != "api":
            raise ValueError("Configure an explicit API binding admin reader identity")
        self._settings = settings
        self._reader_url = settings.binding_admin_reader_database_url
        self._pool: SpeechPool | None = None
        self.provider: PostgresBindingAdminReader | None = None
        self._lifetime = threading.Lock()
        self._diagnostics: _PoolDiagnostics | None = None

    def open(self) -> None:
        with self._lifetime:
            if self.provider is not None:
                raise ValueError("Binding admin reader is already open")
            pool_name = "speech-binding-admin-" + uuid.uuid4().hex
            diagnostic = _PoolDiagnostics(pool_name)
            logger = logging.getLogger("psycopg.pool")
            logger.addFilter(diagnostic)
            self._pool, self._diagnostics = None, diagnostic
            try:
                pool = speech_pool(
                    self._reader_url.get_secret_value(),
                    schema=self._settings.database_schema,
                    max_size=self._settings.binding_receive_concurrency,
                    name=pool_name,
                )
                self._pool = pool
                pool.open()
                self._verify_principal(pool)
                self.provider = PostgresBindingAdminReader(
                    pool, timeout_seconds=self._settings.binding_transaction_timeout_seconds
                )
            except BaseException as error:
                try:
                    if self._pool is not None:
                        self._pool.close()
                finally:
                    logger.removeFilter(diagnostic)
                    self._diagnostics = None
                if not isinstance(error, Exception):
                    raise
                raise ValueError(
                    "Binding admin reader startup rejected; verify migration and minimum role"
                ) from None

    def _verify_principal(self, pool: SpeechPool) -> None:
        with pool.connection(timeout=3) as connection:
            connection.execute("SET LOCAL statement_timeout='3s'")
            identities = connection.execute(
                "SELECT SESSION_USER AS login, CURRENT_USER AS effective"
            ).fetchone()
            if identities is None:
                raise ValueError("Binding admin reader identity is unavailable")
            for role in dict.fromkeys((identities["login"], identities["effective"])):
                self._verify_role(connection, role)

    def _verify_role(self, connection: SpeechConnection, role: str) -> None:
        schema = self._settings.database_schema
        subject = "Binding admin reader"
        row = connection.execute(
            "SELECT r.rolsuper OR pg_catalog.has_schema_privilege(CAST(? AS name),?,'CREATE') "
            "OR pg_catalog.pg_has_role(CAST(? AS name),d.datdba,'MEMBER') OR EXISTS ("
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname=? "
            "AND pg_catalog.pg_has_role(CAST(? AS name),c.relowner,'MEMBER')) AS forbidden "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "WHERE r.rolname=? AND d.datname=CURRENT_DATABASE()",
            (role, schema, role, schema, role, role),
        ).fetchone()
        if row is None or row["forbidden"]:
            raise ValueError(
                "Binding admin reader requires a non-owner runtime identity; use a role that "
                "owns no speech table and holds no schema CREATE grant"
            )
        require_schema_usage(connection, role, schema, subject=subject)
        refuse_foreign_relation_privileges(
            connection,
            role,
            schema,
            _ADMIN_READER_TABLES,
            subject=subject,
            declared_hint="the binding admin reader table set",
        )
        for table in _ADMIN_READER_TABLES:
            qualified = f"{schema}.{table}"
            readable = connection.execute(
                "SELECT pg_catalog.has_table_privilege(CAST(? AS name),?,'SELECT') AS held",
                (role, qualified),
            ).fetchone()
            if readable is None or not readable["held"]:
                raise ValueError(
                    f"{subject} lacks SELECT on {table}; grant SELECT on that table "
                    "or correct the configured schema"
                )
            refuse_table_privileges(
                connection,
                role,
                qualified,
                table,
                ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
                subject=subject,
            )
            # A column grant leaves ``has_table_privilege`` false; a read-only
            # projection must refuse column INSERT/UPDATE/REFERENCES by name (#561).
            refuse_column_privileges(
                connection,
                role,
                qualified,
                table,
                ("INSERT", "UPDATE", "REFERENCES"),
                subject=subject,
            )

    def close(self) -> None:
        with self._lifetime:
            self.provider = None
            try:
                if self._pool is not None:
                    self._pool.close()
            finally:
                if self._diagnostics is not None:
                    logging.getLogger("psycopg.pool").removeFilter(self._diagnostics)
                    self._diagnostics = None


# The lifecycle writer also serves the HTTP publication command: it records one
# evidence row per publication, while the immutable revision itself stays
# SELECT-only here.
_LIFECYCLE_READ_ONLY = ("speech_binding_revisions",)
_LIFECYCLE_INSERT_ONLY = (
    "speech_publications",
    _EVIDENCE_TABLE,
    RETIREMENT_TABLE,
    EVENT_TABLE,
    DISABLE_INTENT_TABLE,
)
_LIFECYCLE_REFERENCE_TABLE = "speech_asset_references"
_LIFECYCLE_TABLES = (
    *_LIFECYCLE_READ_ONLY,
    *_LIFECYCLE_INSERT_ONLY,
    HEAD_TABLE,
    STATE_TABLE,
    _LIFECYCLE_REFERENCE_TABLE,
)
_LIFECYCLE_UPDATABLE_COLUMNS = {
    STATE_TABLE: frozenset(("revision", "generated_at_us")),
    HEAD_TABLE: frozenset(("revision", "revision_id", "updated_at_us")),
    _LIFECYCLE_REFERENCE_TABLE: frozenset(("released_at_us",)),
}
_LIFECYCLE_REFERENCE_SELECT = frozenset(
    ("consumer_kind", "consumer_id", "consumer_revision", "released_at_us")
)


def _table_privilege(connection: SpeechConnection, role: str, table: str, privileges: str) -> bool:
    row = connection.execute(
        "SELECT pg_catalog.has_table_privilege(CAST(? AS name),?,?) AS permitted",
        (role, table, privileges),
    ).fetchone()
    return row is not None and bool(row["permitted"])


def _any_column_privilege(
    connection: SpeechConnection, role: str, table: str, privileges: str
) -> bool:
    row = connection.execute(
        "SELECT pg_catalog.has_any_column_privilege(CAST(? AS name),?,?) AS permitted",
        (role, table, privileges),
    ).fetchone()
    return row is not None and bool(row["permitted"])


def _selected_columns(
    connection: SpeechConnection, role: str, schema: str, table: str, qualified: str
) -> set[str]:
    rows = connection.execute(
        "SELECT column_name, pg_catalog.has_column_privilege(CAST(? AS name),?,column_name,"
        "'SELECT') AS readable FROM information_schema.columns "
        "WHERE table_schema=? AND table_name=?",
        (role, qualified, schema, table),
    ).fetchall()
    return {row["column_name"] for row in rows if row["readable"]}


def _updated_columns(
    connection: SpeechConnection, role: str, schema: str, table: str, qualified: str
) -> set[str]:
    rows = connection.execute(
        "SELECT column_name, pg_catalog.has_column_privilege(CAST(? AS name),?,column_name,"
        "'UPDATE') AS updatable FROM information_schema.columns "
        "WHERE table_schema=? AND table_name=?",
        (role, qualified, schema, table),
    ).fetchall()
    return {row["column_name"] for row in rows if row["updatable"]}


class BindingLifecycleRuntime:
    """Explicit lifecycle writer; startup verifies, never provisions, authority."""

    def __init__(self, settings: Settings) -> None:
        if settings.binding_lifecycle_database_url is None or settings.process_role != "api":
            raise ValueError("Configure an explicit API binding lifecycle identity")
        self._settings = settings
        self._writer_url = settings.binding_lifecycle_database_url
        self._pool: SpeechPool | None = None
        self.provider: PostgresBindingLifecycle | None = None
        self.voice_retirements: PostgresVoiceRetirements | None = None
        self.voice_activations: PostgresVoiceActivations | None = None
        self._lifetime = threading.Lock()
        self._diagnostics: _PoolDiagnostics | None = None

    def open(self) -> None:
        with self._lifetime:
            if self.provider is not None:
                raise ValueError("Binding lifecycle writer is already open")
            pool_name = "speech-binding-lifecycle-" + uuid.uuid4().hex
            diagnostic = _PoolDiagnostics(pool_name)
            logger = logging.getLogger("psycopg.pool")
            logger.addFilter(diagnostic)
            self._pool, self._diagnostics = None, diagnostic
            try:
                pool = speech_pool(
                    self._writer_url.get_secret_value(),
                    schema=self._settings.database_schema,
                    max_size=self._settings.binding_receive_concurrency,
                    name=pool_name,
                )
                self._pool = pool
                pool.open()
                self._verify_principal(pool)
                self.provider = PostgresBindingLifecycle(
                    pool, timeout_seconds=self._settings.binding_transaction_timeout_seconds
                )
                self.voice_retirements = PostgresVoiceRetirements(
                    PostgresPublications(
                        pool, timeout_seconds=self._settings.binding_transaction_timeout_seconds
                    )
                )
                self.voice_activations = PostgresVoiceActivations(
                    PostgresPublications(
                        pool, timeout_seconds=self._settings.binding_transaction_timeout_seconds
                    )
                )
            except BaseException as error:
                try:
                    if self._pool is not None:
                        self._pool.close()
                finally:
                    logger.removeFilter(diagnostic)
                    self._diagnostics = None
                if not isinstance(error, Exception):
                    raise
                raise ValueError(
                    "Binding lifecycle startup rejected; verify migration and minimum role"
                ) from None

    def _verify_principal(self, pool: SpeechPool) -> None:
        with pool.connection(timeout=3) as connection:
            connection.execute("SET LOCAL statement_timeout='3s'")
            identities = connection.execute(
                "SELECT SESSION_USER AS login, CURRENT_USER AS effective"
            ).fetchone()
            if identities is None:
                raise ValueError("Binding lifecycle identity is unavailable")
            for role in dict.fromkeys((identities["login"], identities["effective"])):
                self._verify_role(connection, role)

    def _verify_role(self, connection: SpeechConnection, role: str) -> None:
        schema = self._settings.database_schema
        row = connection.execute(
            "SELECT r.rolsuper OR pg_catalog.has_schema_privilege(CAST(? AS name),?,'CREATE') "
            "OR pg_catalog.pg_has_role(CAST(? AS name),d.datdba,'MEMBER') OR EXISTS ("
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname=? "
            "AND pg_catalog.pg_has_role(CAST(? AS name),c.relowner,'MEMBER')) AS forbidden "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "WHERE r.rolname=? AND d.datname=CURRENT_DATABASE()",
            (role, schema, role, schema, role, role),
        ).fetchone()
        if row is None or row["forbidden"]:
            raise ValueError("Binding lifecycle requires a non-owner runtime identity")
        # The keyed lock row is a declared part of this identity's surface: disabling a
        # binding opens by locking it, so it is excluded from the "no other relation"
        # judgment here and verified on its own below (its privileges are column-level,
        # which the table-level judgment in this query would misread).
        declared = (*_LIFECYCLE_TABLES, COORDINATION_KEYED_LOCK_TABLE)
        other = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relkind IN ('r','p','v','m','f') "
            "AND c.relname NOT IN (" + ",".join("%s" for _ in declared) + ") AND ("
            "pg_catalog.has_table_privilege(CAST(? AS name),c.oid,"
            "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
            "OR pg_catalog.has_any_column_privilege(CAST(? AS name),c.oid,"
            "'SELECT,INSERT,UPDATE,REFERENCES'))) AS forbidden",
            (schema, *declared, role, role),
        ).fetchone()
        if other is None or other["forbidden"]:
            raise ValueError("Binding lifecycle cannot hold other speech table privileges")
        sequences = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relkind='S' "
            "AND CASE WHEN c.relkind='S' THEN pg_catalog.has_sequence_privilege("
            "CAST(? AS name),c.oid,'USAGE,SELECT,UPDATE') ELSE FALSE END) AS forbidden",
            (schema, role),
        ).fetchone()
        if sequences is None or sequences["forbidden"]:
            raise ValueError("Binding lifecycle cannot hold sequence privileges")
        for table in _LIFECYCLE_TABLES:
            qualified = f'"{schema}".{table}'
            if table in _LIFECYCLE_READ_ONLY:
                if not _table_privilege(connection, role, qualified, "SELECT"):
                    raise ValueError("Binding lifecycle lost a required read")
                if _table_privilege(
                    connection, role, qualified, "INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER"
                ):
                    raise ValueError("Binding lifecycle history cannot be writable")
                if _any_column_privilege(connection, role, qualified, "INSERT,UPDATE,REFERENCES"):
                    raise ValueError("Binding lifecycle history cannot carry column writes")
            elif table in _LIFECYCLE_INSERT_ONLY:
                if not _table_privilege(connection, role, qualified, "SELECT,INSERT"):
                    raise ValueError("Binding lifecycle lost an append privilege")
                if _table_privilege(
                    connection, role, qualified, "UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER"
                ):
                    raise ValueError("Binding lifecycle evidence cannot be rewritten")
                if _any_column_privilege(connection, role, qualified, "UPDATE,REFERENCES"):
                    raise ValueError("Binding lifecycle evidence cannot carry column writes")
            elif table == _LIFECYCLE_REFERENCE_TABLE:
                # Voice retirement releases exactly one soft-delete column; the
                # lifecycle role cannot read, append or hard-delete references.
                if _table_privilege(
                    connection, role, qualified, "SELECT,INSERT,DELETE,TRUNCATE,REFERENCES,TRIGGER"
                ):
                    raise ValueError("Binding lifecycle reference privileges are too broad")
                if not _any_column_privilege(connection, role, qualified, "UPDATE"):
                    raise ValueError("Binding lifecycle lost the reference release privilege")
                if (
                    _selected_columns(connection, role, schema, table, qualified)
                    != _LIFECYCLE_REFERENCE_SELECT
                ):
                    raise ValueError("Binding lifecycle reference reads do not match the port")
            elif table == HEAD_TABLE:
                if not _table_privilege(connection, role, qualified, "SELECT,INSERT,UPDATE,DELETE"):
                    raise ValueError("Binding lifecycle lost the pointer privilege")
                if _table_privilege(connection, role, qualified, "TRUNCATE,REFERENCES,TRIGGER"):
                    raise ValueError("Binding lifecycle pointer privileges are too broad")
            else:
                if not _table_privilege(connection, role, qualified, "SELECT"):
                    raise ValueError("Binding lifecycle cannot read the catalogue version")
                if _table_privilege(
                    connection, role, qualified, "INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER"
                ):
                    raise ValueError("Binding lifecycle catalogue version is too writable")
            allowed = _LIFECYCLE_UPDATABLE_COLUMNS.get(table, frozenset())
            if _updated_columns(connection, role, schema, table, qualified) != set(allowed):
                raise ValueError("Binding lifecycle columns do not match the port")
        # Required, not optional: disable opens by locking the binding row, so a role
        # without that surface would fail on its first disable instead of at startup.
        require_coordination_keyed_lock_grants(
            connection, schema, subject="Binding lifecycle writer"
        )

    def close(self) -> None:
        with self._lifetime:
            self.provider = None
            self.voice_retirements = None
            self.voice_activations = None
            try:
                if self._pool is not None:
                    self._pool.close()
            finally:
                if self._diagnostics is not None:
                    logging.getLogger("psycopg.pool").removeFilter(self._diagnostics)
                    self._diagnostics = None
