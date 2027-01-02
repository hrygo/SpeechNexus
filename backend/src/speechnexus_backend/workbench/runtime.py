"""Independent workbench ASGI factory with real PostgreSQL adapters and no runtime DDL."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Any

import httpx
from fastapi import FastAPI

from speechnexus_backend.workbench.app import create_app
from speechnexus_backend.workbench.application.assistant import WorkbenchAssistant
from speechnexus_backend.workbench.application.books import WorkbenchBooks
from speechnexus_backend.workbench.application.deletions import WorkbenchDeletions
from speechnexus_backend.workbench.application.downloads import WorkbenchDownloads
from speechnexus_backend.workbench.application.export_worker import ExportProducer, ExportWorker
from speechnexus_backend.workbench.application.exports import WorkbenchExports
from speechnexus_backend.workbench.application.meetings import WorkbenchMeetings
from speechnexus_backend.workbench.application.minutes_tasks import MinutesTasks
from speechnexus_backend.workbench.application.recovery import WorkbenchRecovery
from speechnexus_backend.workbench.application.render_copies import WorkbenchRenderResultCopies
from speechnexus_backend.workbench.application.render_reconcile import RenderReconciler
from speechnexus_backend.workbench.application.render_units import WorkbenchRenderUnits
from speechnexus_backend.workbench.application.saved_assets import WorkbenchSavedAssets
from speechnexus_backend.workbench.application.studio import WorkbenchStudio
from speechnexus_backend.workbench.application.teleprompter import WorkbenchTeleprompter
from speechnexus_backend.workbench.application.versions import WorkbenchVersions
from speechnexus_backend.workbench.application.voices import WorkbenchVoices
from speechnexus_backend.workbench.domain.minutes_tasks import MinutesTaskConflictError
from speechnexus_backend.workbench.infrastructure.deletion_codec import plan_digest
from speechnexus_backend.workbench.infrastructure.export_media_validation import (
    ExportMediaValidator,
    ExportValidationLimits,
)
from speechnexus_backend.workbench.infrastructure.minio_object_zone import (
    MinioDownloadReader,
    MinioObjectZone,
)
from speechnexus_backend.workbench.infrastructure.openai_text_llm import (
    OpenAiTextLlm,
)
from speechnexus_backend.workbench.infrastructure.postgres_assistant_turns import (
    PostgresAssistantTurns,
)
from speechnexus_backend.workbench.infrastructure.postgres_books import PostgresBooks
from speechnexus_backend.workbench.infrastructure.postgres_deletion_cleanup import (
    PostgresDeletionCleanup,
)
from speechnexus_backend.workbench.infrastructure.postgres_deletions import (
    PostgresDeletionUnitOfWork,
)
from speechnexus_backend.workbench.infrastructure.postgres_downloads import PostgresDownloads
from speechnexus_backend.workbench.infrastructure.postgres_exports import PostgresExports
from speechnexus_backend.workbench.infrastructure.postgres_meetings import PostgresMeetings
from speechnexus_backend.workbench.infrastructure.postgres_minutes_tasks import (
    PostgresMinutesTasks,
)
from speechnexus_backend.workbench.infrastructure.postgres_owned_deletions import (
    PostgresOwnedDeletionCatalog,
)
from speechnexus_backend.workbench.infrastructure.postgres_render_units import (
    PostgresRenderUnits,
)
from speechnexus_backend.workbench.infrastructure.postgres_saved_assets import PostgresSavedAssets
from speechnexus_backend.workbench.infrastructure.postgres_studio import PostgresWorkbenchStudio
from speechnexus_backend.workbench.infrastructure.postgres_teleprompter import (
    PostgresTeleprompter,
)
from speechnexus_backend.workbench.infrastructure.postgres_versions import PostgresVersionUnitOfWork
from speechnexus_backend.workbench.infrastructure.public_artifact_source import (
    PublicArtifactSource,
)
from speechnexus_backend.workbench.infrastructure.public_speech_render_jobs import (
    PublicSpeechRenderJobs,
)
from speechnexus_backend.workbench.infrastructure.public_voice_catalogue import (
    PublicVoiceCatalogue,
)
from speechnexus_backend.workbench.infrastructure.runtime_schema import SCHEMA_REVISION, TABLES
from speechnexus_backend.workbench.infrastructure.studio_extensions_schema import (
    DUBBING_ANNOTATION_UPDATABLE_COLUMNS,
    MEETING_BOOKMARK_UPDATABLE_COLUMNS,
)
from speechnexus_backend.workbench.interfaces.runtime_ingress import RuntimeIngress
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings
from speechnexus_portable_sql.psycopg_driver import connect_async as portable_connect_async
from speechnexus_portable_sql.vendor import dict_row, psycopg, sql

_READ_ONLY = frozenset({"erased_mutation_receipts", "deletion_ledger", "runtime_schema_revision"})
_INSERT = TABLES - _READ_ONLY
_UPDATE_COLUMNS = {
    # 键锁行的 `version` 只是行锁许可列:``FOR UPDATE`` 要求行上某列有 ``UPDATE`` 权限,
    # 写入路径从不改它。列级授权在这里逐列核对,所以这一项必须与 ``grant_runtime_sql`` 一致。
    "keyed_locks": {"version"},
    "content_write_intents": {
        "token",
        "intent",
        "state",
        "object_key",
        "sha256",
        "bytes",
        "updated_at",
    },
    "assistant_turns": {
        "error",
        "output_text",
        "playback_generation",
        "revision",
        "speech_job_id",
        "status",
        "updated_at",
    },
    "export_jobs": {
        "artifact",
        "attempt_no",
        "claim_owner_id",
        "claim_until",
        "claim_version",
        "error",
        "progress_completed",
        "progress_total",
        "status",
        "updated_at",
    },
    "render_units": {
        "dependencies_sha256",
        "model",
        "model_binding_id",
        "model_binding_revision",
        "revision",
        "saved_asset_id",
        "source_artifact_id",
        "source_receipt_id",
        "speech_job_id",
        "status",
        "text",
        "updated_at",
        "voice_id",
        "voice_revision",
    },
    "projects": {"metadata_revision"},
    "transcripts": {"head_revision"},
    "dubbing_segment_annotations": set(DUBBING_ANNOTATION_UPDATABLE_COLUMNS),
    "meeting_bookmarks": set(MEETING_BOOKMARK_UPDATABLE_COLUMNS),
    "meetings": {
        "version",
        "updated_at",
        "ended_at",
        "sealed_revision",
        "sealed_revision_id",
        "source_sha256",
        "minutes_id",
    },
    "minutes_tasks": {
        "status",
        "attempt",
        "attempt_token",
        "version",
        "updated_at",
        "result_text",
        "error_code",
    },
    "minutes_attempts": {
        "outcome",
        "finished_at",
        "input_tokens",
        "output_tokens",
        "completion_digest",
        "completion_confirmed",
    },
    "teleprompter_states": {
        "script_revision",
        "visible_position",
        "manual_hold",
        "updated_at",
    },
}


_log = logging.getLogger(__name__)

_MINUTES_BATCH = 8
_EXPORT_BATCH = 4
_RENDER_SETTLE_BATCH = 12


class RuntimeStartupError(RuntimeError):
    def __init__(self, detail: str = "") -> None:
        # The sentence alone is indistinguishable across a wrong grant face, an
        # authentication refusal and an unreachable server: every refusal now names
        # the check it refused. ``detail`` is built from catalog constants (relation,
        # column, privilege and revision names) and, when a driver call raised, from
        # ``_database_error_detail``, which strips the DSN, conninfo entries and the
        # textual server target before the message escapes.
        message = "Workbench runtime database is unavailable or unsafe."
        super().__init__(message if not detail else f"{message} {detail}")


#: A driver message is the diagnosis, but it can also quote the connection: libpq
#: prints the server it dialled, and a translated DSN surfaces verbatim. These three
#: shapes are the only ones that carry an address or a credential; the server's own
#: words (``password authentication failed``, ``database "x" does not exist``) stay.
_DSN_IN_MESSAGE = re.compile(r"(?i)\bpostgres(?:ql)?(?:\+\w+)?://\S+")
_CONNINFO_ENTRY = re.compile(
    r"(?i)\b(password|passfile|user|host|hostaddr|port|dbname|service|options|sslmode)"
    r"\s*=\s*(?:'[^']*'|\S+)"
)
_SERVER_TARGET = re.compile(
    r"(?i)connection to server (?:at \"[^\"]*\", port \d+|on socket \"[^\"]*\")"
)
_MAX_DATABASE_DETAIL = 200


def _database_error_detail(error: BaseException) -> str:
    """Name the database error without echoing where or as whom we connected.

    The SQLSTATE is deliberately left out: this module branches on catalog facts,
    never on a vendor code, and the exception class plus the server's own sentence
    already say what refused (``OperationalError: ...
    password authentication failed``, ``InsufficientPrivilege: permission denied``).
    """
    diagnostic = getattr(error, "diag", None)
    primary = getattr(diagnostic, "message_primary", None) if diagnostic is not None else None
    message = " ".join(str(primary or error).split())
    message = _DSN_IN_MESSAGE.sub("<dsn>", message)
    message = _SERVER_TARGET.sub("connection to server at <server>", message)
    message = _CONNINFO_ENTRY.sub(lambda entry: f"{entry.group(1)}=<redacted>", message)
    if len(message) > _MAX_DATABASE_DETAIL:
        message = message[:_MAX_DATABASE_DETAIL].rstrip() + "..."
    name = type(error).__name__
    return f"{name}: {message}" if message else name


async def _refuse_table_privilege(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    schema: str,
    privilege: str,
    tables: tuple[str, ...] | None = None,
) -> None:
    """Name the first relation that still confers a whole-table authority."""
    scope = "" if tables is None else " AND c.relname = ANY(?) "
    parameters: tuple[Any, ...] = (
        (schema, privilege)
        if tables is None
        else (
            schema,
            privilege,
            list(tables),
        )
    )
    row = await (
        await connection.execute(
            "SELECT c.relname AS name FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relkind IN ('r','p','v','m','f') "
            f"AND pg_catalog.has_table_privilege(c.oid,?){scope}"
            "ORDER BY c.relname",
            parameters,
        )
    ).fetchone()
    if row is not None:
        raise RuntimeStartupError(
            f"runtime role must not hold {privilege} on {row['name']}; revoke that table grant"
        )


async def _refuse_column_privilege(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    schema: str,
    privilege: str,
    tables: tuple[str, ...] | None = None,
) -> None:
    """A column grant leaves the table predicate false; compare it directly."""
    scope = "" if tables is None else " AND c.relname = ANY(?) "
    parameters: tuple[Any, ...] = (
        (schema, privilege)
        if tables is None
        else (
            schema,
            privilege,
            list(tables),
        )
    )
    row = await (
        await connection.execute(
            "SELECT c.relname AS name FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=? AND c.relkind IN ('r','p','v','m','f') "
            f"AND pg_catalog.has_any_column_privilege(c.oid,?){scope}"
            "ORDER BY c.relname",
            parameters,
        )
    ).fetchone()
    if row is not None:
        raise RuntimeStartupError(
            f"runtime role must not hold column {privilege} on {row['name']}; "
            "revoke that column grant"
        )


_REACHABLE_ROLES = """
WITH RECURSIVE reachable(oid, name) AS (
    SELECT r.oid, r.rolname FROM pg_catalog.pg_roles r WHERE r.rolname = current_user
  UNION
    SELECT g.oid, g.rolname
    FROM reachable
    JOIN pg_catalog.pg_auth_members m ON m.member = reachable.oid
    JOIN pg_catalog.pg_roles g ON g.oid = m.roleid
)
"""


async def _refuse_foreign_relation_privileges(
    connection: psycopg.AsyncConnection[dict[str, Any]],
    schema: str,
    subject: str = "runtime",
) -> None:
    """The workbench identity owns authority on its own schema and nowhere else.

    Granting the workbench surface to a wide runtime identity (the API's ``sn_api``
    holds schema-wide privileges on ``speech``) would satisfy every check that only
    looks at the configured schema while the same login could still read or write
    the speech product tables. The reference deployment therefore provisions two
    dedicated non-owner roles, and sharing one is a startup failure here, not a
    deployment convention: the identity's authority is exactly its declared
    relations, so any grant in another product schema is a stray grant to revoke.

    The scan judges the login *and* every role it can `SET ROLE` into, because that
    is the reach a request would get: a wide role granted `WITH INHERIT FALSE`
    confers nothing to the login and is invisible to every privilege predicate over
    it, yet one `SET ROLE` makes the session that role. It waits for the reach to
    carry a relation privilege rather than refusing the membership itself: both the
    runtime and the cleanup path reset the session to the login identity (a DSN
    `role=` switch is settled the same way, `tests/integration/test_workbench_runtime.py`
    and `tests/integration/test_workbench_recovery_postgres.py` carry those cases), so
    a group role confined to the workbench schema — or one whose only distinction is a
    role attribute — is a normal deployment shape and stays legal.
    ``current_user`` is the login identity the connection already reset to.
    """
    row = await (
        # 标量子查询只取第一次命中的角色名:方言没有 `LIMIT`,
        # `MIN(rt.name)` 与「按名字排序取第一行」表达同一件事。
        await connection.execute(
            _REACHABLE_ROLES
            + """
            SELECT n.nspname AS schema, c.relname AS name, current_user AS login,
                (
                    SELECT MIN(rt.name) FROM reachable rt
                    WHERE CASE WHEN c.relkind = 'S'
                        THEN pg_catalog.has_sequence_privilege(
                            rt.oid, c.oid, 'USAGE,SELECT,UPDATE')
                        ELSE pg_catalog.has_table_privilege(rt.oid, c.oid,
                                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                            OR pg_catalog.has_any_column_privilege(rt.oid, c.oid,
                                'SELECT,INSERT,UPDATE,REFERENCES')
                    END
                ) AS via
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
                AND n.nspname <> ?
                AND c.relkind IN ('r','p','v','m','f','S')
                AND EXISTS (
                    SELECT 1 FROM reachable rt
                    WHERE CASE WHEN c.relkind = 'S'
                        THEN pg_catalog.has_sequence_privilege(
                            rt.oid, c.oid, 'USAGE,SELECT,UPDATE')
                        ELSE pg_catalog.has_table_privilege(rt.oid, c.oid,
                                'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                            OR pg_catalog.has_any_column_privilege(rt.oid, c.oid,
                                'SELECT,INSERT,UPDATE,REFERENCES')
                    END
                )
            ORDER BY n.nspname, c.relname
            """,
            (schema,),
        )
    ).fetchone()
    if row is not None:
        # The configured schema is deliberately absent from the message: it is a
        # deployment-chosen identifier whereas the foreign relation is product
        # vocabulary an operator can act on.
        via = "" if row["via"] == row["login"] else f"; reachable through role {row['via']}"
        raise RuntimeStartupError(
            f"{subject} role must not hold privileges on {row['schema']}.{row['name']}"
            f"{via}; the workbench identity is scoped to its own schema, so revoke "
            "the foreign grant instead of sharing a wider role"
        )


async def check_database(settings: WorkbenchSettings) -> None:
    """Read-only, bounded preflight; never create roles, grant, migrate or repair."""
    connection: psycopg.AsyncConnection[dict[str, Any]] | None = None
    # Every refusal names the stage it refused: an authentication refusal at
    # ``connect`` and a wrong grant face at ``column UPDATE surface`` used to raise
    # the same bare sentence, which cost a CI-only debugging session each time.
    stage = "connect"
    try:
        async with asyncio.timeout(5):
            connection = await portable_connect_async(
                settings.database_url.get_secret_value(),
                autocommit=True,
                connect_timeout=3,
                row_factory=dict_row,
            )
            # Never inherit a role switch or search_path from the DSN, PGOPTIONS or a
            # service file: the checked identity must be the login identity that every
            # business connection also resets to, resolved only inside pg_catalog.
            # RESET ROLE is a no-op for a startup-packet -c role=; SET ROLE NONE
            # always restores session_user.
            await connection.execute("SET ROLE NONE")
            await connection.execute("SET search_path = pg_catalog")
            await connection.execute("SET statement_timeout = 3000")
            await connection.execute("BEGIN READ ONLY")
            stage = "login identity"
            identity = await (
                await connection.execute(
                    """
                    SELECT session_user AS login, current_user AS effective,
                        r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                        OR r.rolbypassrls OR pg_has_role(n.nspowner,'MEMBER')
                        OR pg_has_role(d.datdba,'MEMBER')
                        OR has_schema_privilege(n.oid,'CREATE') AS unsafe,
                        has_schema_privilege(n.oid,'USAGE') AS usable
                    FROM pg_roles r, pg_namespace n, pg_database d
                    WHERE r.rolname=session_user AND n.nspname=?
                        AND d.datname=current_database()
                    """,
                    (settings.database_schema,),
                )
            ).fetchone()
            if identity is None:
                raise RuntimeStartupError(
                    "startup check login identity refused: the login role, the "
                    "workbench schema and the database did not resolve as one row"
                )
            if (
                identity["login"] != identity["effective"]
                or identity["unsafe"]
                or not identity["usable"]
            ):
                raise RuntimeStartupError(
                    "startup check login identity refused: "
                    f"login={identity['login']} effective={identity['effective']} "
                    f"unsafe={identity['unsafe']} usable={identity['usable']}"
                )
            stage = "table surface"
            rows = await (
                await connection.execute(
                    """
                    SELECT c.relname AS name,c.relkind AS kind,
                        pg_has_role(c.relowner,'MEMBER') AS owned,
                        has_table_privilege(c.oid,'SELECT') AS readable,
                        has_table_privilege(c.oid,'INSERT') AS insertable,
                        has_any_column_privilege(c.oid,'INSERT') AS any_insert,
                        has_table_privilege(c.oid,'DELETE,TRUNCATE') AS destructive
                    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname=? AND c.relkind IN ('r','p','v','m','f')
                    """,
                    (settings.database_schema,),
                )
            ).fetchall()
            names = {row["name"] for row in rows}
            if names != TABLES:
                raise RuntimeStartupError(
                    "startup check table surface refused: "
                    f"missing={sorted(TABLES - names)} unexpected={sorted(names - TABLES)}"
                )
            # REFERENCES is a whole-table authority the runtime never needs, and
            # table-level INSERT on a read-only table is judged on its own rather
            # than inferred from ``has_any_column_privilege`` (#561). Column
            # grants stay invisible to every table predicate, so each column
            # decision compares columns directly.
            stage = "table and column privileges"
            await _refuse_table_privilege(connection, settings.database_schema, "REFERENCES")
            await _refuse_table_privilege(connection, settings.database_schema, "TRIGGER")
            read_only = tuple(sorted(_READ_ONLY))
            await _refuse_table_privilege(connection, settings.database_schema, "INSERT", read_only)
            for privilege in ("INSERT", "UPDATE", "REFERENCES"):
                await _refuse_column_privilege(
                    connection, settings.database_schema, privilege, read_only
                )
            await _refuse_column_privilege(connection, settings.database_schema, "REFERENCES")
            stage = "write surface"
            for row in rows:
                name = row["name"]
                if row["kind"] != "r":
                    refusal = f"kind={row['kind']}"
                elif row["owned"]:
                    refusal = "the identity is a member of the table owner"
                elif row["destructive"]:
                    refusal = "DELETE or TRUNCATE is granted"
                elif not row["readable"]:
                    refusal = "SELECT is not granted"
                elif name in _INSERT and not row["insertable"]:
                    refusal = "INSERT is not granted"
                elif name in _READ_ONLY and row["any_insert"]:
                    refusal = "INSERT is granted on a read-only table"
                else:
                    continue
                raise RuntimeStartupError(f"startup check table {name} refused: {refusal}")
            stage = "column UPDATE surface"
            updates = await (
                await connection.execute(
                    """
                    SELECT c.relname AS name,a.attname AS column
                    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                        JOIN pg_attribute a ON a.attrelid=c.oid
                    WHERE n.nspname=? AND a.attnum>0 AND NOT a.attisdropped
                        AND c.relkind='r' AND has_column_privilege(c.oid,a.attnum,'UPDATE')
                    """,
                    (settings.database_schema,),
                )
            ).fetchall()
            expected_columns = {
                (table, column) for table, columns in _UPDATE_COLUMNS.items() for column in columns
            }
            actual_columns = {(row["name"], row["column"]) for row in updates}
            if actual_columns != expected_columns:
                missing = sorted(".".join(pair) for pair in expected_columns - actual_columns)
                unexpected = sorted(".".join(pair) for pair in actual_columns - expected_columns)
                raise RuntimeStartupError(
                    "startup check column UPDATE surface refused: "
                    f"missing={missing} unexpected={unexpected}"
                )
            # A surface that is exact inside its own schema can still be a shared
            # identity; the foreign check is what makes "do not reuse sn_api" a gate.
            stage = "foreign relation privileges"
            await _refuse_foreign_relation_privileges(connection, settings.database_schema)
            stage = "schema revision"
            marker = await (
                await connection.execute(
                    sql.SQL("SELECT singleton,revision FROM {}.runtime_schema_revision").format(
                        sql.Identifier(settings.database_schema)
                    )
                )
            ).fetchall()
            if marker != [{"singleton": True, "revision": SCHEMA_REVISION}]:
                raise RuntimeStartupError(
                    f"startup check schema revision refused: expected a singleton row at "
                    f"revision {SCHEMA_REVISION}, found {marker!r}"
                )
    except (psycopg.Error, TimeoutError, ValueError, TypeError, KeyError) as error:
        raise RuntimeStartupError(
            f"startup check {stage} raised {_database_error_detail(error)}"
        ) from None
    finally:
        if connection is not None:
            # Disconnect the read-only transaction without an unbounded rollback.
            connection.pgconn.finish()


async def check_cleanup_identity(settings: WorkbenchSettings) -> None:
    """The ledger replay identity must stay narrow and explicit.

    Recovery erases confirmed content, so it must never run as the schema owner or any
    privileged role: a cleanup DSN pointed at the owner would silently bypass the narrow
    grants a deletion worker is supposed to hold. It is also held to the two boundaries
    the serving identity is held to — no privileges outside the workbench schema, counting
    every role it can SET ROLE into — because that reach is how an otherwise narrow login
    still gets at the speech product schema.
    """
    if settings.cleanup_database_url is None:
        return
    connection: psycopg.AsyncConnection[dict[str, Any]] | None = None
    try:
        async with asyncio.timeout(5):
            connection = await portable_connect_async(
                settings.cleanup_database_url.get_secret_value(),
                autocommit=True,
                connect_timeout=3,
                row_factory=dict_row,
            )
            # Judge the login identity, not a role a DSN or PGOPTIONS could select.
            await connection.execute("SET ROLE NONE")
            await connection.execute("SET search_path = pg_catalog")
            identity = await (
                await connection.execute(
                    """
                    SELECT session_user AS login, current_user AS effective,
                        r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                        OR r.rolbypassrls OR pg_has_role(n.nspowner,'MEMBER')
                        OR pg_has_role(d.datdba,'MEMBER')
                        OR pg_has_role(r.oid,'pg_read_all_data','MEMBER')
                        OR pg_has_role(r.oid,'pg_write_all_data','MEMBER') AS unsafe,
                        has_schema_privilege(n.oid,'USAGE') AS usable
                    FROM pg_roles r, pg_namespace n, pg_database d
                    WHERE r.rolname=session_user AND n.nspname=?
                        AND d.datname=current_database()
                    """,
                    (settings.database_schema,),
                )
            ).fetchone()
            if (
                identity is None
                or identity["login"] != identity["effective"]
                or identity["unsafe"]
                or not identity["usable"]
            ):
                raise RuntimeStartupError
            # The erasing identity is judged by the same two boundaries as the
            # serving one: it may not reach a relation outside the workbench
            # schema and it may not hold a membership it could SET ROLE into. A
            # cleanup DSN pointed at the API's wide identity would otherwise pass
            # every check above while erasing with the API's whole authority.
            await _refuse_foreign_relation_privileges(
                connection, settings.database_schema, "cleanup"
            )
    except psycopg.Error, TimeoutError, ValueError, TypeError, KeyError:
        raise RuntimeStartupError from None
    finally:
        if connection is not None:
            connection.pgconn.finish()


def _object_zone(settings: WorkbenchSettings) -> MinioObjectZone | None:
    if settings.object_endpoint is None:
        return None
    assert settings.object_bucket is not None
    assert settings.object_access_key is not None
    assert settings.object_secret_key is not None
    return MinioObjectZone(
        settings.object_endpoint,
        settings.object_bucket,
        settings.object_access_key.get_secret_value(),
        settings.object_secret_key.get_secret_value(),
        prefix=settings.object_prefix,
    )


def _speech_client(settings: WorkbenchSettings) -> httpx.AsyncClient | None:
    if settings.speech_base_url is None:
        return None
    # A fixed base URL, no redirect following and bounded reads: artifact copies never
    # reach a client-supplied host. A private address is not itself an egress proof.
    return httpx.AsyncClient(
        base_url=settings.speech_base_url,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=3, read=60, write=60, pool=3),
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
    )


async def _sweep_deletions(recovery: WorkbenchRecovery, interval: float) -> None:
    """Keep the deletion promise while serving; cancellation ends the loop.

    A failed pass is logged and retried: the ledger still records what is owed, and the
    next tick or the next start replays it.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await recovery.run()
        except Exception:
            # Adapter exceptions can contain content, SQL or private endpoints.
            _log.error("deletion sweep failed; the ledger still records what is owed")


async def _dispatch_minutes_once(minutes: MinutesTasks, workspace_id: str) -> None:
    """Dispatch one bounded page; a failed read or task leaves the queue as it was."""
    try:
        queued = await minutes.queued_ids(workspace_id, limit=_MINUTES_BATCH)
    except Exception:
        _log.error("minutes queue could not be read; the next pass retries")
        return
    for task_id in queued:
        try:
            await minutes.execute(task_id)
        except asyncio.CancelledError:
            raise
        except MinutesTaskConflictError:
            # Another instance holds the claim; the queue still records one outcome.
            _log.info("minutes task %s is claimed elsewhere", task_id)
        except Exception:
            _log.error("minutes task %s did not finish in this pass", task_id)


async def _dispatch_minutes(minutes: MinutesTasks, workspace_id: str, interval: float) -> None:
    """Dispatch queued Minutes work while serving; cancellation ends the loop.

    Each pass reads the durable queue again, so a restart, a failed pass or an operator
    cancel cannot leave work claimed without a recorded outcome.
    """
    while True:
        await asyncio.sleep(interval)
        await _dispatch_minutes_once(minutes, workspace_id)


async def _dispatch_exports(worker: ExportWorker, interval: float) -> None:
    """Produce queued exports while serving; cancellation ends the loop.

    The queue is the durable record: a pass claims a bounded page, publishes object
    bytes before the database reference and records outcomes for completed attempts.
    A failed pass is diagnosed without exception content. This loop only claims
    queued jobs; running claims and unknown completions need separate recovery.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await worker.run_once(limit=_EXPORT_BATCH)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Adapter failures may contain content or private service details.
            _log.error("export pass failed; inspect durable export state before retrying")


async def _settle_render_generations(
    reconciler: RenderReconciler, workspace_id: str, interval: float
) -> None:
    """Apply terminal speech Job outcomes to their generating units.

    A pass reads the durable unit rows, so a restart cannot forget an attempt; an
    unreadable Job leaves the unit generating for the next pass.
    """
    while True:
        await asyncio.sleep(interval)
        try:
            await reconciler.settle(workspace_id=workspace_id, limit=_RENDER_SETTLE_BATCH)
            await reconciler.restore_copies(workspace_id=workspace_id, limit=_RENDER_SETTLE_BATCH)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.error("render settlement pass failed; units stay generating")


def _deletion_recovery(
    settings: WorkbenchSettings, objects: MinioObjectZone | None
) -> WorkbenchRecovery | None:
    """Startup replay of accepted deletions, when a cleanup identity is configured."""
    if settings.cleanup_database_url is None:
        return None
    worker = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(
            settings.cleanup_database_url.get_secret_value(),
            schema=settings.database_schema,
            max_connections=2,
        ),
        meetings=True,
        objects=objects,
        owned=PostgresOwnedDeletionCatalog(),
    )
    return WorkbenchRecovery(worker, worker)


def create_runtime_app(
    settings: WorkbenchSettings, *, export_producer: ExportProducer | None = None
) -> FastAPI:
    """Construct without I/O; the server must execute ASGI lifespan before accepting requests."""
    versions = PostgresVersionUnitOfWork(
        settings.database_url.get_secret_value(),
        schema=settings.database_schema,
        max_connections=settings.max_connections,
    )
    objects = _object_zone(settings)
    client = _speech_client(settings)
    if client is None or objects is None:
        # `disabled` in the capability report means this *deployment* did not configure
        # the saved-asset zone -- the code has the routes. Name the keys here so an
        # operator reads a wiring gap, not a missing feature (#1354).
        _log.warning(
            "workbench: transcription reported disabled because the saved-asset zone is "
            "unconfigured; set all five or none: "
            "SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL, "
            "SPEECHNEXUS_WORKBENCH_OBJECT_ENDPOINT, "
            "SPEECHNEXUS_WORKBENCH_OBJECT_BUCKET, "
            "SPEECHNEXUS_WORKBENCH_OBJECT_ACCESS_KEY, "
            "SPEECHNEXUS_WORKBENCH_OBJECT_SECRET_KEY"
        )
    # The intranet text LLM stays off until the deployment names an approved loopback or
    # private endpoint, a pinned model and the qualification it relies on. The adapter
    # checks the endpoint, so a public host fails at startup rather than at first use.
    llm = OpenAiTextLlm(settings.llm_configuration())
    # The base owns voice design, cloning, validation and publication; the workbench only
    # reads the published catalogue back, and only when a speech base is configured.
    voices = (
        None
        if client is None
        else WorkbenchVoices(PublicVoiceCatalogue(client, deadline_seconds=30))
    )
    # Minutes generation is the workbench's own LLM call: the queue records the profile
    # before the model is asked, so a deployment change cannot rewrite accepted work.
    minutes = MinutesTasks(PostgresMinutesTasks(versions), llm)
    recovery = _deletion_recovery(settings, objects)
    # Export production stays inert until the deployment both asks for it and supplies a
    # producer: workbench assembly consumes saved audio and never invokes inference.
    exports = PostgresExports(versions)
    export_worker = ExportWorker(
        exports,
        objects,
        export_producer,
        ExportMediaValidator(
            ExportValidationLimits(
                max_output_bytes=settings.export_max_output_bytes,
                max_unpacked_bytes=settings.export_max_unpacked_bytes,
                max_archive_entries=settings.export_max_archive_entries,
                max_audio_seconds=settings.export_max_audio_seconds,
                timeout_seconds=settings.export_validation_timeout_seconds,
            )
        ),
    )
    # Deployment-derived capability states, in the contract's canonical order:
    # "disabled" means this deployment deliberately does not offer it,
    # "unavailable" means it is asked for but a required dependency is missing, and
    # "available" means the serving runtime really can carry it out. Consumers read
    # these instead of guessing readiness, and never fill a capability in themselves.
    capabilities = {
        "transcription": (
            "disabled" if client is None else "available" if objects is not None else "unavailable"
        ),
        "meeting_minutes": "available" if llm.profile is not None else "disabled",
        "assistant": (
            "disabled"
            if llm.profile is None
            else "available"
            if client is not None
            else "unavailable"
        ),
        # Manual reading is local to the workbench; voice following is not part of this
        # capability and stays out of the reported state.
        "teleprompter": "available",
        "audiobook_export": (
            "available"
            if settings.export_interval_seconds > 0 and export_worker.enabled
            else "unavailable"
            if settings.export_interval_seconds > 0
            else "disabled"
        ),
    }
    render_jobs = None if client is None else PublicSpeechRenderJobs(client)
    render_units = WorkbenchRenderUnits(PostgresRenderUnits(versions), render_jobs)
    books = WorkbenchBooks(PostgresBooks(versions))
    saved_assets = (
        None
        if objects is None or client is None
        else WorkbenchSavedAssets(
            PostgresSavedAssets(versions),
            PublicArtifactSource(client, deadline_seconds=settings.saved_asset_deadline_seconds),
            objects,
        )
    )
    render_copies = (
        None if saved_assets is None else WorkbenchRenderResultCopies(books, saved_assets)
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Adapters own only short per-request connections; these two owned handles are
        # the only long-lived ones and are released with the application, including when
        # the startup check refuses the database.
        sweeper: asyncio.Task[None] | None = None
        dispatcher: asyncio.Task[None] | None = None
        exports_dispatcher: asyncio.Task[None] | None = None
        render_settler: asyncio.Task[None] | None = None
        try:
            await check_database(settings)
            if recovery is not None:
                await check_cleanup_identity(settings)
                # Finish replay before content workers or HTTP handlers can run (ADR 0005).
                await recovery.run()
                if settings.embedded_workers:
                    sweeper = asyncio.create_task(
                        _sweep_deletions(recovery, settings.cleanup_interval_seconds)
                    )
            if settings.embedded_workers:
                if llm.profile is not None:
                    dispatcher = asyncio.create_task(
                        _dispatch_minutes(
                            minutes, settings.workspace_id, settings.minutes_interval_seconds
                        )
                    )
                if settings.export_interval_seconds > 0 and export_worker.enabled:
                    exports_dispatcher = asyncio.create_task(
                        _dispatch_exports(export_worker, settings.export_interval_seconds)
                    )
                if settings.render_settle_interval_seconds > 0 and render_jobs is not None:
                    render_settler = asyncio.create_task(
                        _settle_render_generations(
                            RenderReconciler(render_units, render_jobs, render_copies),
                            settings.workspace_id,
                            settings.render_settle_interval_seconds,
                        )
                    )
            yield
        finally:
            if dispatcher is not None:
                dispatcher.cancel()
                with suppress(asyncio.CancelledError):
                    await dispatcher
            if exports_dispatcher is not None:
                exports_dispatcher.cancel()
                with suppress(asyncio.CancelledError):
                    await exports_dispatcher
            if render_settler is not None:
                render_settler.cancel()
                with suppress(asyncio.CancelledError):
                    await render_settler
            if sweeper is not None:
                sweeper.cancel()
                with suppress(asyncio.CancelledError):
                    await sweeper
            if client is not None:
                await client.aclose()
            if objects is not None:
                objects.close()

    assistant_service = WorkbenchAssistant(PostgresAssistantTurns(versions), llm)
    exports_service = WorkbenchExports(exports)
    studio_service = WorkbenchStudio(
        PostgresWorkbenchStudio(versions),
        voices=voices,
        render_units=render_units,
        exports=exports_service,
        assistant=assistant_service,
        llm_enabled=llm.profile is not None,
    )
    app = create_app(
        WorkbenchVersions(versions),
        # An accepted deletion is a promise the deployment must be able to keep, so the
        # deletion routes stay unavailable until a cleanup identity is configured.
        None
        if settings.cleanup_database_url is None
        else WorkbenchDeletions(
            PostgresDeletionUnitOfWork(
                versions, meetings=True, owned=PostgresOwnedDeletionCatalog()
            ),
            digest_plan=plan_digest,
        ),
        meetings=WorkbenchMeetings(PostgresMeetings(versions), llm),
        teleprompter=WorkbenchTeleprompter(PostgresTeleprompter(versions)),
        saved_assets=saved_assets,
        downloads=None
        if objects is None
        else WorkbenchDownloads(
            PostgresDownloads(versions),
            MinioDownloadReader(
                objects,
                max_bytes=settings.download_max_bytes,
                timeout_seconds=settings.download_timeout_seconds,
            ),
            max_active=settings.download_max_active,
        ),
        download_timeout_seconds=settings.download_timeout_seconds,
        voices=voices,
        studio=studio_service,
        books=books,
        # The same deployment-configured intranet LLM serves the assistant; with none
        # configured it reports a stable disabled error instead of a client-chosen model.
        assistant=assistant_service,
        exports=exports_service,
        capabilities=capabilities,
        render_units=render_units,
        default_workspace_id=settings.workspace_id,
        deployment_id=settings.deployment_id,
        cursor_key=settings.cursor_key.get_secret_value().encode("utf-8"),
        max_json_bytes=settings.max_json_bytes,
        body_timeout_seconds=settings.body_timeout_seconds,
        lifespan=lifespan,
    )
    app.add_middleware(
        RuntimeIngress,
        allowed_hosts=settings.allowed_hosts,
        allowed_origins=settings.allowed_origins,
    )
    return app


def create_app_from_env() -> FastAPI:
    """uvicorn speechnexus_backend.workbench.runtime:create_app_from_env --factory"""
    return create_runtime_app(WorkbenchSettings())
