"""Standalone workbench background worker (WS-2 S3.2 / Epic #343).

Runs outside the HTTP ``workbench-api`` ASGI process so export assembly, Minutes
generation, render-unit settlement, and periodic deletion sweeps never contend with
request-serving lifespans.

Mandatory startup barrier (ADR 0005 / WS-2 §2.3):
Before claiming any export, Minutes task, or render settlement work, the worker
verifies both non-owner database identities and executes ``WorkbenchRecovery.run()``
using ``SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL`` to replay every pending accepted
deletion. Any missing cleanup DSN, unsafe role, schema revision mismatch, or ledger
replay failure aborts startup with a non-zero exit code.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from typing import Any, Final, TextIO

import httpx

from speechnexus_backend.workbench.application.books import WorkbenchBooks
from speechnexus_backend.workbench.application.export_worker import ExportProducer, ExportWorker
from speechnexus_backend.workbench.application.minutes_tasks import MinutesTasks
from speechnexus_backend.workbench.application.recovery import WorkbenchRecovery
from speechnexus_backend.workbench.application.render_copies import WorkbenchRenderResultCopies
from speechnexus_backend.workbench.application.render_reconcile import RenderReconciler
from speechnexus_backend.workbench.application.render_units import WorkbenchRenderUnits
from speechnexus_backend.workbench.application.saved_assets import WorkbenchSavedAssets
from speechnexus_backend.workbench.domain.minutes_tasks import MinutesTaskConflictError
from speechnexus_backend.workbench.infrastructure.export_media_validation import (
    ExportMediaValidator,
    ExportValidationLimits,
)
from speechnexus_backend.workbench.infrastructure.minio_object_zone import MinioObjectZone
from speechnexus_backend.workbench.infrastructure.openai_text_llm import OpenAiTextLlm
from speechnexus_backend.workbench.infrastructure.postgres_books import PostgresBooks
from speechnexus_backend.workbench.infrastructure.postgres_deletion_cleanup import (
    PostgresDeletionCleanup,
)
from speechnexus_backend.workbench.infrastructure.postgres_exports import PostgresExports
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
from speechnexus_backend.workbench.infrastructure.postgres_versions import (
    PostgresVersionUnitOfWork,
)
from speechnexus_backend.workbench.infrastructure.public_artifact_source import (
    PublicArtifactSource,
)
from speechnexus_backend.workbench.infrastructure.public_speech_render_jobs import (
    PublicSpeechRenderJobs,
)
from speechnexus_backend.workbench.infrastructure.runtime_schema import SCHEMA_REVISION
from speechnexus_backend.workbench.migrate import role_of
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings
from speechnexus_portable_sql.psycopg_driver import connect_async as portable_connect_async
from speechnexus_portable_sql.vendor import dict_row, psycopg, sql

_LOG = logging.getLogger(__name__)

_MINUTES_BATCH: Final = 8
_EXPORT_BATCH: Final = 4
_RENDER_SETTLE_BATCH: Final = 12


class WorkbenchWorkerStartupError(RuntimeError):
    """Raised when preflight or the mandatory deletion replay barrier refuses startup."""


async def _verify_worker_identity(dsn: str, schema: str, *, label: str) -> None:
    connection: psycopg.AsyncConnection[dict[str, Any]] | None = None
    try:
        async with asyncio.timeout(5):
            connection = await portable_connect_async(
                dsn,
                autocommit=True,
                connect_timeout=3,
                row_factory=dict_row,
            )
            await connection.execute("SET ROLE NONE")
            await connection.execute("SET search_path = pg_catalog")
            await connection.execute("SET statement_timeout = 3000")
            await connection.execute("BEGIN READ ONLY")
            identity = await (
                await connection.execute(
                    """
                    SELECT session_user AS login, current_user AS effective,
                        r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                        OR r.rolbypassrls OR pg_has_role(n.nspowner,'MEMBER')
                        OR pg_has_role(d.datdba,'MEMBER')
                        OR has_schema_privilege(n.oid,'CREATE')
                        OR pg_has_role(r.oid,'pg_read_all_data','MEMBER')
                        OR pg_has_role(r.oid,'pg_write_all_data','MEMBER') AS unsafe,
                        has_schema_privilege(n.oid,'USAGE') AS usable
                    FROM pg_roles r, pg_namespace n, pg_database d
                    WHERE r.rolname=session_user AND n.nspname=?
                        AND d.datname=current_database()
                    """,
                    (schema,),
                )
            ).fetchone()
            if (
                identity is None
                or identity["login"] != identity["effective"]
                or identity["unsafe"]
                or not identity["usable"]
            ):
                raise WorkbenchWorkerStartupError(
                    f"workbench worker {label} identity failed non-owner preflight"
                )
            if label == "runtime":
                marker = await (
                    await connection.execute(
                        sql.SQL(
                            "SELECT singleton, revision FROM {}.runtime_schema_revision"
                        ).format(sql.Identifier(schema))
                    )
                ).fetchall()
                if marker != [{"singleton": True, "revision": SCHEMA_REVISION}]:
                    raise WorkbenchWorkerStartupError(
                        f"workbench worker expected schema revision {SCHEMA_REVISION}"
                    )
    except WorkbenchWorkerStartupError:
        raise
    except (psycopg.Error, TimeoutError, ValueError, TypeError, KeyError) as exc:
        raise WorkbenchWorkerStartupError(
            f"workbench worker {label} database check failed ({type(exc).__name__})"
        ) from None
    finally:
        if connection is not None:
            connection.pgconn.finish()


def _build_object_zone(settings: WorkbenchSettings) -> MinioObjectZone | None:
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


def _build_speech_client(settings: WorkbenchSettings) -> httpx.AsyncClient | None:
    if settings.speech_base_url is None:
        return None
    return httpx.AsyncClient(
        base_url=settings.speech_base_url,
        follow_redirects=False,
        timeout=httpx.Timeout(connect=3, read=60, write=60, pool=3),
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
    )


async def _dispatch_minutes_once(minutes: MinutesTasks, workspace_id: str) -> None:
    try:
        queued = await minutes.queued_ids(workspace_id, limit=_MINUTES_BATCH)
    except Exception:
        _LOG.error("minutes queue could not be read; the next pass retries")
        return
    for task_id in queued:
        try:
            await minutes.execute(task_id)
        except asyncio.CancelledError:
            raise
        except MinutesTaskConflictError:
            _LOG.info("minutes task %s is claimed elsewhere", task_id)
        except Exception:
            _LOG.error("minutes task %s did not finish in this pass", task_id)


async def _sleep_or_stop(stop: asyncio.Event, interval: float) -> None:
    with suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=max(0.01, interval))


async def _sweep_deletions_loop(
    stop: asyncio.Event, recovery: WorkbenchRecovery, interval: float
) -> None:
    while not stop.is_set():
        await _sleep_or_stop(stop, interval)
        if stop.is_set():
            break
        try:
            await recovery.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.error("deletion sweep failed; the ledger still records what is owed")


async def _dispatch_minutes_loop(
    stop: asyncio.Event, minutes: MinutesTasks, workspace_id: str, interval: float
) -> None:
    while not stop.is_set():
        await _sleep_or_stop(stop, interval)
        if stop.is_set():
            break
        await _dispatch_minutes_once(minutes, workspace_id)


async def _dispatch_exports_loop(
    stop: asyncio.Event, worker: ExportWorker, interval: float
) -> None:
    while not stop.is_set():
        await _sleep_or_stop(stop, interval)
        if stop.is_set():
            break
        try:
            await worker.run_once(limit=_EXPORT_BATCH)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.error("export pass failed; inspect durable export state before retrying")


async def _settle_renders_loop(
    stop: asyncio.Event, reconciler: RenderReconciler, workspace_id: str, interval: float
) -> None:
    while not stop.is_set():
        await _sleep_or_stop(stop, interval)
        if stop.is_set():
            break
        try:
            await reconciler.settle(workspace_id=workspace_id, limit=_RENDER_SETTLE_BATCH)
            await reconciler.restore_copies(workspace_id=workspace_id, limit=_RENDER_SETTLE_BATCH)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.error("render settlement pass failed; units stay generating")


async def run_workbench_worker(
    settings: WorkbenchSettings,
    *,
    once: bool = False,
    stop: asyncio.Event | None = None,
    export_producer: ExportProducer | None = None,
    owner_id: str | None = None,
) -> None:
    """Verify identities, run mandatory deletion ledger replay, then execute worker loops."""
    if settings.cleanup_database_url is None:
        raise WorkbenchWorkerStartupError(
            "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL is required for "
            "speechnexus-workbench-worker startup deletion replay barrier"
        )
    runtime_dsn = settings.database_url.get_secret_value()
    cleanup_dsn = settings.cleanup_database_url.get_secret_value()
    runtime_role = role_of(runtime_dsn)
    cleanup_role = role_of(cleanup_dsn)
    if runtime_role is not None and runtime_role == cleanup_role:
        raise WorkbenchWorkerStartupError(
            "SPEECHNEXUS_WORKBENCH_DATABASE_URL and "
            "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL must name distinct roles"
        )

    objects = _build_object_zone(settings)
    client = _build_speech_client(settings)
    try:
        await _verify_worker_identity(runtime_dsn, settings.database_schema, label="runtime")
        await _verify_worker_identity(cleanup_dsn, settings.database_schema, label="cleanup")

        cleanup_worker = PostgresDeletionCleanup(
            PostgresVersionUnitOfWork(
                cleanup_dsn,
                schema=settings.database_schema,
                max_connections=2,
            ),
            meetings=True,
            objects=objects,
            owned=PostgresOwnedDeletionCatalog(),
        )
        recovery = WorkbenchRecovery(cleanup_worker, cleanup_worker)
        # Mandatory startup barrier: replay accepted deletions before claiming any work.
        await recovery.run()

        versions = PostgresVersionUnitOfWork(
            runtime_dsn,
            schema=settings.database_schema,
            max_connections=settings.max_connections,
        )
        llm = OpenAiTextLlm(settings.llm_configuration())
        minutes = MinutesTasks(PostgresMinutesTasks(versions), llm)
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
            owner_id=owner_id,
        )
        render_jobs = None if client is None else PublicSpeechRenderJobs(client)
        render_units = WorkbenchRenderUnits(PostgresRenderUnits(versions), render_jobs)
        books = WorkbenchBooks(PostgresBooks(versions))
        saved_assets = (
            None
            if objects is None or client is None
            else WorkbenchSavedAssets(
                PostgresSavedAssets(versions),
                PublicArtifactSource(
                    client, deadline_seconds=settings.saved_asset_deadline_seconds
                ),
                objects,
            )
        )
        render_copies = (
            None if saved_assets is None else WorkbenchRenderResultCopies(books, saved_assets)
        )
        reconciler = (
            None
            if render_jobs is None
            else RenderReconciler(render_units, render_jobs, render_copies)
        )

        if once:
            if llm.profile is not None:
                await _dispatch_minutes_once(minutes, settings.workspace_id)
            if settings.export_interval_seconds > 0 and export_worker.enabled:
                await export_worker.run_once(limit=_EXPORT_BATCH)
            if settings.render_settle_interval_seconds > 0 and reconciler is not None:
                await reconciler.settle(
                    workspace_id=settings.workspace_id, limit=_RENDER_SETTLE_BATCH
                )
                await reconciler.restore_copies(
                    workspace_id=settings.workspace_id, limit=_RENDER_SETTLE_BATCH
                )
            return

        stop_event = asyncio.Event() if stop is None else stop
        if stop is None:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                with suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)

        tasks: list[asyncio.Task[None]] = [
            asyncio.create_task(
                _sweep_deletions_loop(stop_event, recovery, settings.cleanup_interval_seconds),
                name="workbench-deletion-sweep",
            )
        ]
        if llm.profile is not None:
            tasks.append(
                asyncio.create_task(
                    _dispatch_minutes_loop(
                        stop_event,
                        minutes,
                        settings.workspace_id,
                        settings.minutes_interval_seconds,
                    ),
                    name="workbench-minutes-dispatch",
                )
            )
        if settings.export_interval_seconds > 0 and export_worker.enabled:
            tasks.append(
                asyncio.create_task(
                    _dispatch_exports_loop(
                        stop_event, export_worker, settings.export_interval_seconds
                    ),
                    name="workbench-export-dispatch",
                )
            )
        if settings.render_settle_interval_seconds > 0 and reconciler is not None:
            tasks.append(
                asyncio.create_task(
                    _settle_renders_loop(
                        stop_event,
                        reconciler,
                        settings.workspace_id,
                        settings.render_settle_interval_seconds,
                    ),
                    name="workbench-render-settle",
                )
            )
        try:
            await stop_event.wait()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        if client is not None:
            await client.aclose()
        if objects is not None:
            objects.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speechnexus-workbench-worker",
        description=(
            "Run the standalone SpeechNexus Workbench background worker with mandatory "
            "startup deletion-ledger replay and bucket-fenced export leases."
        ),
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run the startup deletion replay barrier and one pass of enabled workers, then exit.",
    )
    parser.add_argument(
        "--owner-id",
        default=None,
        help="Optional explicit claim_owner_id for export lease attribution.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    export_producer: ExportProducer | None = None,
) -> int:
    args = _parser().parse_args(argv)
    stdout = sys.stdout if out is None else out
    stderr = sys.stderr if err is None else err
    previous_env: dict[str, str] | None = None
    if env is not None:
        previous_env = dict(os.environ)
        os.environ.clear()
        os.environ.update(env)
    try:
        try:
            settings = WorkbenchSettings()
        except Exception as exc:
            print(
                f"FAIL: workbench worker configuration refused ({type(exc).__name__})",
                file=stderr,
            )
            return 1
        try:
            asyncio.run(
                run_workbench_worker(
                    settings,
                    once=args.once,
                    export_producer=export_producer,
                    owner_id=args.owner_id,
                )
            )
        except WorkbenchWorkerStartupError as exc:
            print(f"FAIL: {exc}", file=stderr)
            return 1
        except Exception as exc:
            print(
                f"FAIL: workbench worker startup or execution failed ({type(exc).__name__})",
                file=stderr,
            )
            return 1
        print("OK: workbench worker finished cleanly", file=stdout)
        return 0
    finally:
        if previous_env is not None:
            os.environ.clear()
            os.environ.update(previous_env)


if __name__ == "__main__":  # pragma: no cover - console-script entry
    raise SystemExit(main())
