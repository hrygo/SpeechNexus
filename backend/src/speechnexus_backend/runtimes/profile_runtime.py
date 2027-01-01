"""Owned profile writer lifetime; startup verifies but never provisions authority."""

from __future__ import annotations

import logging
import threading
import uuid

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.profile_lifecycle import ProfilePublicationVerifier
from speechnexus_backend.speech.infrastructure.postgres_pool import (
    SpeechConnection,
    SpeechPool,
    speech_pool,
)
from speechnexus_backend.speech.infrastructure.profile_publication_evidence import (
    EVIDENCE_FILE_VARIABLE,
    DeploymentFilePublicationVerifier,
    load_reviewed_publications,
)
from speechnexus_backend.speech.infrastructure.profile_publications_postgres import PostgresProfiles


class _PoolDiagnostics(logging.Filter):
    def __init__(self, name: str) -> None:
        super().__init__()
        self._pool_name = name

    def filter(self, record: logging.LogRecord) -> bool:
        if self._pool_name in record.getMessage():
            record.msg, record.args = "Profile database connection unavailable", ()
            record.exc_info = record.exc_text = record.stack_info = None
        return True


def _publication_authority(settings: Settings) -> ProfilePublicationVerifier:
    """Resolve the deployment's publication authority before any pool exists.

    The writer exists to serve drafts *and* publications, so enabling it without
    a readable authority source asks the operator to declare which revision
    definitions and validation reports a deployment actually reviewed. There is
    no built-in or fallback document: without this input the previous behaviour
    was to accept the request and answer 503 ``profile_result_unknown`` from
    inside the writer, which is a configuration error disguised as an outage.
    """
    path = settings.profile_publication_evidence_file
    if path is None:
        raise ValueError(
            f"{EVIDENCE_FILE_VARIABLE} is required when "
            "SPEECHNEXUS_PROFILE_WRITER_DATABASE_URL enables the profile writer: "
            "publication authority is deployment-owned reviewed evidence, and an "
            "unwired authority would answer every publication with "
            "503 profile_result_unknown"
        )
    return DeploymentFilePublicationVerifier(load_reviewed_publications(path))


class ProfileRuntime:
    def __init__(self, settings: Settings) -> None:
        if (
            settings.profile_publication_evidence_file is not None
            and settings.profile_writer_database_url is None
        ):
            raise ValueError(
                f"{EVIDENCE_FILE_VARIABLE} is configured but "
                "SPEECHNEXUS_PROFILE_WRITER_DATABASE_URL is blank; the reviewed "
                "publication evidence has no profile writer to authorize"
            )
        if settings.profile_writer_database_url is None or settings.process_role != "api":
            raise ValueError("Configure an explicit API profile writer identity")
        self._settings = settings
        # Resolve the authority before opening a pool: a rejected configuration
        # fails startup naming the variable and owns no connection.
        self._verifier = _publication_authority(settings)
        self._pool: SpeechPool | None = None
        self.provider: PostgresProfiles | None = None
        # Only this object's connection-pool lifetime is protected here. Profile
        # allocation/idempotency are coordinated by the existing PG transactions.
        self._lifetime = threading.Lock()
        self._diagnostics: _PoolDiagnostics | None = None

    def open(self) -> None:
        with self._lifetime:
            if self.provider is not None:
                raise ValueError("Profile writer is already open")
            secret = self._settings.profile_writer_database_url
            assert secret is not None
            pool_name = "speech-profile-" + uuid.uuid4().hex
            diagnostic = _PoolDiagnostics(pool_name)
            logger = logging.getLogger("psycopg.pool")
            logger.addFilter(diagnostic)
            self._pool, self._diagnostics = None, diagnostic
            try:
                pool = speech_pool(
                    secret.get_secret_value(),
                    schema=self._settings.database_schema,
                    max_size=self._settings.profile_receive_concurrency,
                    name=pool_name,
                )
                self._pool = pool
                pool.open()
                self._verify_principal(pool)
                self.provider = PostgresProfiles(
                    pool,
                    timeout_seconds=self._settings.profile_transaction_timeout_seconds,
                    verifier=self._verifier,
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
                    "Profile writer startup rejected; verify migration and minimum role"
                ) from None

    def _verify_principal(self, pool: SpeechPool) -> None:
        with pool.connection(timeout=3) as connection:
            connection.execute("SET LOCAL statement_timeout='3s'")
            identities = connection.execute(
                "SELECT SESSION_USER AS login, CURRENT_USER AS effective"
            ).fetchone()
            if identities is None:
                raise ValueError("Profile writer identity is unavailable")
            # A startup role can hide the login's authority. RESET ROLE restores
            # that startup role, not necessarily the login. Inspect both names
            # directly without changing any connection role or server grants.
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
            raise ValueError("Profile writer requires a non-owner runtime identity")
        extra = connection.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relkind IN ('r','p','v','m','f') "
            "AND c.relname NOT IN ('speech_profile_families','speech_profile_revisions',"
            "'speech_profile_commands','speech_profile_publications','speech_profile_lifecycle_intents',"
            "'speech_profile_lifecycle_results') AND ("
            "pg_catalog.has_table_privilege(CAST(? AS name),c.oid,"
            "'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
            "OR pg_catalog.has_any_column_privilege(CAST(? AS name),c.oid,"
            "'SELECT,INSERT,UPDATE,REFERENCES'))) AS forbidden",
            (schema, role, role),
        ).fetchone()
        if extra is None or extra["forbidden"]:
            raise ValueError("Profile writer cannot hold other speech table privileges")
        for table in (
            "speech_profile_families",
            "speech_profile_revisions",
            "speech_profile_commands",
            "speech_profile_publications",
            "speech_profile_lifecycle_intents",
            "speech_profile_lifecycle_results",
        ):
            name = f'"{schema}".{table}'
            # A table-level UPDATE grants every column, so the exact column-set
            # comparison below would reject it only incidentally. Check it
            # explicitly, and never use has_table_privilege to infer a column
            # grant: under column-only grants it stays false (#549).
            broad = connection.execute(
                "SELECT pg_catalog.has_table_privilege("
                "CAST(? AS name),?,'UPDATE') AS table_update, "
                "pg_catalog.has_table_privilege(CAST(? AS name),?,'REFERENCES') "
                "AS table_reference, "
                "pg_catalog.has_any_column_privilege(CAST(? AS name),?,'REFERENCES') "
                "AS column_reference",
                (role, name, role, name, role, name),
            ).fetchone()
            if broad is None:
                raise ValueError("Profile writer privilege metadata is unavailable")
            if broad["table_update"]:
                raise ValueError("Profile writer holds table-level UPDATE")
            if broad["column_reference"] and not broad["table_reference"]:
                raise ValueError("Profile writer holds column REFERENCES")
            row = connection.execute(
                "SELECT pg_catalog.has_table_privilege(CAST(? AS name),?,'SELECT') "
                "AND pg_catalog.has_table_privilege(CAST(? AS name),?,'INSERT') "
                "AND NOT pg_catalog.has_table_privilege(CAST(? AS name),?,'DELETE') "
                "AND NOT pg_catalog.has_table_privilege(CAST(? AS "
                "name),?,'TRUNCATE,REFERENCES,TRIGGER') "
                "AS permitted",
                (role, name, role, name, role, name, role, name),
            ).fetchone()
            if row is None or not row["permitted"]:
                raise ValueError("Profile writer privileges do not match the port")
            # SELECT ... FOR UPDATE needs UPDATE on at least one column. key_digest is
            # the serializing key; the immutability trigger rejects actual intent updates.
            mutable = (
                {"latest_revision", "current_revision"}
                if table == "speech_profile_families"
                else {"command_state", "revision", "error_code"}
                if table == "speech_profile_commands"
                else {"key_digest"}
                if table == "speech_profile_lifecycle_intents"
                else {"status", "retired_at_us", "disabled_reason"}
                if table == "speech_profile_publications"
                else set()
            )
            columns = connection.execute(
                "SELECT column_name, pg_catalog.has_column_privilege(CAST(? AS name),?,column_name,"
                "'UPDATE') AS updatable FROM information_schema.columns "
                "WHERE table_schema=? AND table_name=?",
                (role, name, schema, table),
            ).fetchall()
            if not columns or {c["column_name"] for c in columns if c["updatable"]} != mutable:
                raise ValueError("Profile immutable history cannot be updatable")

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
