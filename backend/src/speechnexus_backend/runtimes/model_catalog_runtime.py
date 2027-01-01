"""Read-only model catalogue identity; it may read published facts and nothing else.

The catalogue is public, so its reader must not be able to reach drafts, commands,
coordination history or any write path. It reads the publication table, the
published-only security-barrier view, the transactional revision state, the
visibility tombstones and the selected-revision pointer, never the draft
revision table. Startup
verifies the granted surface instead of trusting configuration.
"""

from __future__ import annotations

import logging
import threading
import uuid
from typing import Any

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.infrastructure.catalog_revision_schema import (
    RETIREMENT_TABLE,
    STATE_TABLE,
)
from speechnexus_backend.speech.infrastructure.model_catalog_postgres import PostgresModelCatalog
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechConnection,
    SpeechPool,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.publication_lifecycle_schema import HEAD_TABLE
from speechnexus_backend.speech.infrastructure.voice_catalogue_postgres import (
    PostgresVoiceCatalogue,
)
from speechnexus_backend.speech.infrastructure.voice_catalogue_schema import VOICE_READER_VIEW

READABLE = frozenset(
    {
        "speech_publications",
        "speech_published_binding_revisions",
        STATE_TABLE,
        RETIREMENT_TABLE,
        HEAD_TABLE,
    }
)


class _PoolDiagnostics(logging.Filter):
    def __init__(self, pool_name: str) -> None:
        super().__init__()
        self._pool_name = pool_name

    def filter(self, record: logging.LogRecord) -> bool:
        if self._pool_name in record.getMessage():
            record.msg, record.args = "Model catalogue connection unavailable", ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


class ModelCatalogRuntime:
    def __init__(self, settings: Settings) -> None:
        if settings.model_catalog_reader_database_url is None or settings.process_role != "api":
            raise ValueError("Configure an explicit API model catalogue reader identity")
        self._settings = settings
        self._pool: SpeechPool | None = None
        self.catalogue: PostgresModelCatalog | None = None
        self.voices: PostgresVoiceCatalogue | None = None
        self._lifetime = threading.Lock()
        self._diagnostics: _PoolDiagnostics | None = None

    def open(self) -> None:
        with self._lifetime:
            if self.catalogue is not None:
                raise ValueError("Model catalogue reader is already open")
            secret = self._settings.model_catalog_reader_database_url
            assert secret is not None
            name = "speech-catalogue-" + uuid.uuid4().hex
            diagnostic = _PoolDiagnostics(name)
            logger = logging.getLogger("psycopg.pool")
            logger.addFilter(diagnostic)
            self._diagnostics = diagnostic
            try:
                pool = speech_pool(
                    secret.get_secret_value(),
                    schema=self._settings.database_schema,
                    max_size=self._settings.model_catalog_read_concurrency,
                    name=name,
                )
                self._pool = pool
                pool.open()
                with pool.connection(timeout=3) as connection:
                    connection.execute("SET LOCAL statement_timeout='3s'")
                    self._verify_read_only(connection)
                # Static, fail-closed projection, never a live admission answer. This
                # reader's grant admits published tables only (READABLE), while every
                # fact admission turns on -- engine_instances, runtime_instance_heads,
                # resource_pools, workspace_quotas, speech_assets -- sits outside it, so
                # a grant wide enough to read them is rejected at startup by
                # _verify_role, and that refusal reaches an operator only as the generic
                # text raised below: `from None` suppresses the traceback context and
                # keeps the real reason in __context__ alone. The catalogue therefore
                # reports the ReadinessFacts defaults -- engine_ready=false,
                # quality_qualified=false, admission_state=unavailable -- and answers no
                # admission question; live answers are the create response and the
                # contract's admission-readiness route (#863).
                #
                # Wiring live facts would not change this answer, and the contract now
                # says so (#941): admission_state is a static projection, not a live
                # verdict for a workspace. Admission is computed per workspace
                # (public_job_admission.py:695, :514) while /v1/models carries
                # no workspace (models.py:42), so this block reports the projection
                # that the contract describes -- `unavailable` until per-workspace
                # facts exist -- rather than a currently admissible answer it could
                # never produce. The readiness route is still a placeholder (#863).
                self.catalogue = PostgresModelCatalog(
                    pool, timeout_seconds=self._settings.model_catalog_read_timeout_seconds
                )
                self.voices = PostgresVoiceCatalogue(
                    pool, timeout_seconds=self._settings.model_catalog_read_timeout_seconds
                )
            except BaseException as error:
                try:
                    if self._pool is not None:
                        self._pool.close()
                        self._pool = None
                finally:
                    logger.removeFilter(diagnostic)
                    self._diagnostics = None
                if not isinstance(error, Exception):
                    raise
                raise ValueError(
                    "Model catalogue reader startup rejected; verify migration and reader role"
                ) from None

    def _verify_read_only(self, connection: SpeechConnection) -> None:
        identities = connection.execute(
            "SELECT SESSION_USER AS login, CURRENT_USER AS effective"
        ).fetchone()
        if identities is None:
            raise ValueError("Model catalogue reader identity unavailable")
        reached = connection.execute(
            "WITH RECURSIVE reachable(role_oid) AS ("
            "SELECT oid FROM pg_catalog.pg_roles WHERE rolname IN (?,?) UNION "
            "SELECT membership.roleid FROM pg_catalog.pg_auth_members AS membership "
            "JOIN reachable ON membership.member=reachable.role_oid"
            ") SELECT role.rolname FROM pg_catalog.pg_roles AS role "
            "JOIN reachable ON role.oid=reachable.role_oid ORDER BY role.rolname",
            (identities["login"], identities["effective"]),
        ).fetchall()
        if not reached:
            raise ValueError("Model catalogue reader has no auditable role")
        roles = {row["rolname"] for row in reached}
        # PostgreSQL reserves the pg_ prefix for built-in roles. Rejecting the
        # whole namespace is an allowlist: application roles remain auditable and
        # future predefined roles (monitor, server-file, signalling, ...) cannot
        # slip through a growing denylist.
        predefined = sorted(role for role in roles if role.startswith("pg_"))
        if predefined:
            raise ValueError(
                "Model catalogue reader inherits predefined PostgreSQL role(s) "
                + ",".join(predefined)
            )
        for role in sorted(roles):
            self._verify_role(connection, role, roles)

    def _verify_role(
        self, connection: SpeechConnection, role: str, reachable_roles: set[str]
    ) -> None:
        schema = self._settings.database_schema
        privileged = connection.execute(
            "SELECT r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication "
            "OR r.rolbypassrls "
            "OR NOT COALESCE(pg_catalog.has_schema_privilege(CAST(? AS name),?,'USAGE'),false) "
            "OR EXISTS (SELECT 1 FROM pg_catalog.pg_namespace n "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
            "AND (pg_catalog.pg_has_role(CAST(? AS name),n.nspowner,'MEMBER') "
            "OR pg_catalog.has_schema_privilege(CAST(? AS name),n.oid,'CREATE'))) "
            "OR pg_catalog.pg_has_role(CAST(? AS name),d.datdba,'MEMBER') "
            "OR pg_catalog.has_database_privilege(CAST(? AS name),d.oid,'CREATE') OR EXISTS ("
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname !~ '^pg_' "
            "AND n.nspname <> 'information_schema' "
            "AND pg_catalog.pg_has_role(CAST(? AS name),c.relowner,'MEMBER')) AS forbidden "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "WHERE r.rolname=? AND d.datname=CURRENT_DATABASE()",
            (role, schema, role, role, role, role, role, role),
        ).fetchone()
        if privileged is None or privileged["forbidden"]:
            raise ValueError("Model catalogue reader requires a non-owner, non-creator identity")

        temporary = connection.execute(
            "SELECT grantee.rolname AS grantee FROM pg_catalog.pg_database AS d "
            "CROSS JOIN LATERAL pg_catalog.aclexplode("
            "COALESCE(d.datacl, pg_catalog.acldefault('d', d.datdba))) AS acl "
            "JOIN pg_catalog.pg_roles AS grantee ON grantee.oid=acl.grantee "
            "WHERE d.datname=pg_catalog.current_database() AND acl.grantee <> 0 "
            "AND acl.privilege_type='TEMPORARY'"
        ).fetchall()
        if any(row["grantee"] in reachable_roles for row in temporary):
            raise ValueError("Model catalogue reader must not hold database TEMP privilege")

        rows: list[dict[str, Any]] = connection.execute(
            "SELECT n.nspname AS schema_name, c.relname, "
            "pg_catalog.has_table_privilege(CAST(? AS name),c.oid,'SELECT') AS can_select, "
            "pg_catalog.has_any_column_privilege(CAST(? AS name),c.oid,'SELECT') AS "
            "can_select_column, "
            "pg_catalog.has_table_privilege(CAST(? AS name),c.oid,"
            "'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') AS can_write, "
            "pg_catalog.has_any_column_privilege(CAST(? AS name),c.oid,"
            "'INSERT,UPDATE,REFERENCES') AS can_write_column "
            "FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
            "AND c.relkind IN ('r','p','v','m','f')",
            (role, role, role, role),
        ).fetchall()
        for row in rows:
            if row["can_write"] or row["can_write_column"]:
                raise ValueError("Model catalogue reader must not write any table")
            if (row["can_select"] or row["can_select_column"]) and (
                row["schema_name"] != schema or row["relname"] not in READABLE | {VOICE_READER_VIEW}
            ):
                raise ValueError("Model catalogue reader reads beyond its published surface")
        missing = READABLE - {
            row["relname"] for row in rows if row["schema_name"] == schema and row["can_select"]
        }
        if missing:
            raise ValueError("Model catalogue reader lacks SELECT on " + ",".join(sorted(missing)))

        sequences: list[dict[str, Any]] = connection.execute(
            "SELECT n.nspname AS schema_name, c.relname "
            "FROM pg_catalog.pg_class AS c "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid=c.relnamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' "
            "AND c.relkind='S' AND ("
            "pg_catalog.has_sequence_privilege(CAST(? AS name),c.oid,'SELECT') OR "
            "pg_catalog.has_sequence_privilege(CAST(? AS name),c.oid,'USAGE') OR "
            "pg_catalog.has_sequence_privilege(CAST(? AS name),c.oid,'UPDATE'))",
            (role, role, role),
        ).fetchall()
        if sequences:
            raise ValueError("Model catalogue reader must not use any sequence")

        definer = connection.execute(
            "SELECT CAST(CAST(p.oid AS regprocedure) AS text) AS signature FROM "
            "pg_catalog.pg_proc AS p "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid=p.pronamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND p.prosecdef "
            # 存在性探针:方言没有 `LIMIT`,由 `fetchone()` 只取一行。
            "AND pg_catalog.has_function_privilege(CAST(? AS name),p.oid,'EXECUTE')",
            (role,),
        ).fetchone()
        if definer is not None:
            raise ValueError("Model catalogue reader must not execute SECURITY DEFINER functions")

    def close(self) -> None:
        with self._lifetime:
            self.catalogue = None
            self.voices = None
            if self._pool is not None:
                self._pool.close()
                self._pool = None
            if self._diagnostics is not None:
                logging.getLogger("psycopg.pool").removeFilter(self._diagnostics)
                self._diagnostics = None
