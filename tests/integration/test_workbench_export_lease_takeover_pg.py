"""Live PostgreSQL integration evidence for WS-2 / S3.2 (Epic #343 / W-BOOK-EXPORT).

Verifies:
1. Red Line III isolation & startup grant parity: ``workbench/runtime.py``
   ``check_database()`` passes with the 4 mutable lease columns
   (``claim_owner_id``, ``claim_version``, ``claim_until``, ``attempt_no``),
   while ``speech/infrastructure/role_grants.json`` contains zero workbench entries.
2. Controlled v12 -> v13 ``speechnexus-workbench-migrate`` upgrade on live PG with
   deterministic ``bucket_no = SHA-256(id)[:8] % 65536`` backfill.
3. WS-2 §3 Counterexample 1:
   - Worker A claims under ``workbench.keyed_locks(bucket_no)`` (``attempt_no=1``),
     stages ``staging/exports/<id>/attempt-1``, and pauses past ``claim_until``;
   - Worker B takes over (``attempt_no=2``), stages ``attempt-2``, commits
     ``status='succeeded'``, and cleans up ``staging/exports/<id>/attempt-*``;
   - Resuming Worker A hits ``(id, status, claim_version, attempt_no)`` CAS
     ``rowcount == 0`` (``ExportLeaseLostError``), preserves Worker B's artifact,
     and cleans up ``attempt-1``;
   - Poison-pill export after 3 expired attempts transitions directly to
     ``status='failed'`` with non-null ``export_lease_attempts_exhausted`` error
     JSON without re-invoking the producer;
   - Expired ``status='cancelling'`` export converges directly to ``cancelled``;
   - All 4 terminal states (``succeeded``, ``failed``, ``cancelled``, ``expired``)
     clean up ``staging/exports/<id>/attempt-*``.
4. Standalone ``speechnexus-workbench-worker`` mandatory deletion replay barrier
   (non-zero exit before claiming work on failure) and ``embedded_workers=False``
   separation from ``workbench-api``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr
from tests.fake.export_media import export_validator, synthetic_export_zip

from speechnexus_backend.workbench import migrate
from speechnexus_backend.workbench.application.books import WorkbenchBooks
from speechnexus_backend.workbench.application.deletions import WorkbenchDeletions
from speechnexus_backend.workbench.application.export_worker import (
    EXPORT_MAX_ATTEMPTS,
    ExportWorker,
    ProducedExport,
    staging_attempt_key,
)
from speechnexus_backend.workbench.application.exports import WorkbenchExports
from speechnexus_backend.workbench.application.recovery import (
    RecoveryIncompleteError,
    WorkbenchRecovery,
)
from speechnexus_backend.workbench.application.render_units import WorkbenchRenderUnits
from speechnexus_backend.workbench.application.versions import WorkbenchVersions
from speechnexus_backend.workbench.domain.deletion import DeletionTarget
from speechnexus_backend.workbench.domain.exports import ExportJob
from speechnexus_backend.workbench.infrastructure.deletion_codec import plan_digest
from speechnexus_backend.workbench.infrastructure.exports_schema import export_bucket_no
from speechnexus_backend.workbench.infrastructure.postgres_books import PostgresBooks
from speechnexus_backend.workbench.infrastructure.postgres_deletions import (
    PostgresDeletionUnitOfWork,
)
from speechnexus_backend.workbench.infrastructure.postgres_exports import PostgresExports
from speechnexus_backend.workbench.infrastructure.postgres_owned_deletions import (
    PostgresOwnedDeletionCatalog,
)
from speechnexus_backend.workbench.infrastructure.postgres_render_units import (
    PostgresRenderUnits,
)
from speechnexus_backend.workbench.infrastructure.postgres_versions import (
    PostgresVersionUnitOfWork,
)
from speechnexus_backend.workbench.infrastructure.runtime_schema import (
    EXPORT_LEASE_UPGRADE_FROM_REVISION,
    SCHEMA_REVISION,
)
from speechnexus_backend.workbench.runtime import (
    RuntimeStartupError,
    check_cleanup_identity,
    check_database,
    create_runtime_app,
)
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings
from speechnexus_backend.workers import workbench_worker

pytestmark = [pytest.mark.integration]

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ROLE_GRANTS_JSON = (
    _REPO_ROOT / "backend/src/speechnexus_backend/speech/infrastructure/role_grants.json"
)
WORKSPACE = "workspace-s32-exports"
ZIP_A = synthetic_export_zip(chapters=1)
ZIP_B = synthetic_export_zip(chapters=1)


def _require_pg_dsn() -> str:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure SPEECHNEXUS_TEST_DATABASE_URL; skip is not evidence")
    return url


class _InMemoryStagingZone:
    """Deterministic ObjectZone recording both final and staging/exports/* objects."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.staging: dict[str, bytes] = {}
        self.staging_write_history: list[str] = []
        self.staging_delete_history: list[str] = []

    async def put(self, *, key: str, body: BytesIO, length: int) -> None:
        data = body.read(length)
        assert len(data) == length
        self.objects[key] = data

    async def put_staging(self, *, key: str, body: BytesIO, length: int) -> None:
        data = body.read(length)
        assert len(data) == length
        self.staging[key] = data
        self.staging_write_history.append(key)

    async def delete_staging_prefix(self, *, prefix: str) -> int:
        self.staging_delete_history.append(prefix)
        matched = [k for k in self.staging if k.startswith(prefix)]
        for key in matched:
            del self.staging[key]
        return len(matched)

    async def erase_prefix(self, *, prefix: str) -> int:
        matched = [k for k in self.objects if k.startswith(prefix)]
        for key in matched:
            del self.objects[key]
        return len(matched)

    def close(self) -> None:
        return None


@dataclass(frozen=True)
class _WorkbenchPgCluster:
    owner_dsn: str
    db_name: str
    schema: str
    runtime_role: str
    cleanup_role: str
    runtime_dsn: str
    cleanup_dsn: str

    def settings(self, **overrides: Any) -> WorkbenchSettings:
        base: dict[str, Any] = {
            "database_url": SecretStr(self.runtime_dsn),
            "cleanup_database_url": SecretStr(self.cleanup_dsn),
            "database_schema": self.schema,
            "workspace_id": WORKSPACE,
            "deployment_id": "deployment-s32-pg",
            "cursor_key": SecretStr("synthetic-32-character-cursor-key-s32"),
        }
        base.update(overrides)
        return WorkbenchSettings(**base)

    def migrate_env(self) -> dict[str, str]:
        return {
            "SPEECHNEXUS_MIGRATION_DATABASE_URL": self.owner_dsn,
            "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA": self.schema,
            "SPEECHNEXUS_WORKBENCH_DATABASE_URL": self.runtime_dsn,
            "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL": self.cleanup_dsn,
        }


@pytest.fixture
def wb_pg() -> Iterator[_WorkbenchPgCluster]:
    base_dsn = _require_pg_dsn()
    token = uuid.uuid4().hex[:10]
    db_name = f"sn_s32_wb_{token}"
    schema = f"wb_{token}"
    runtime_role = f"sn_wb_rt_{token}"
    cleanup_role = f"sn_wb_cl_{token}"
    secret = "sn_s32_role_secret_01"

    base_info = conninfo_to_dict(base_dsn)
    control = psycopg.connect(base_dsn, autocommit=True)
    try:
        control.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        owner_dsn = make_conninfo("", **{**base_info, "dbname": db_name})
        with psycopg.connect(owner_dsn, autocommit=True) as db_owner:
            db_owner.execute(
                sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db_name))
            )
            db_owner.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
            for role_name in (runtime_role, cleanup_role):
                db_owner.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOINHERIT PASSWORD {}"
                    ).format(sql.Identifier(role_name), sql.Literal(secret))
                )
                db_owner.execute(
                    sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                        sql.Identifier(db_name), sql.Identifier(role_name)
                    )
                )

        runtime_dsn = make_conninfo(
            "",
            **{**base_info, "dbname": db_name, "user": runtime_role, "password": secret},
        )
        cleanup_dsn = make_conninfo(
            "",
            **{**base_info, "dbname": db_name, "user": cleanup_role, "password": secret},
        )
        cluster = _WorkbenchPgCluster(
            owner_dsn=owner_dsn,
            db_name=db_name,
            schema=schema,
            runtime_role=runtime_role,
            cleanup_role=cleanup_role,
            runtime_dsn=runtime_dsn,
            cleanup_dsn=cleanup_dsn,
        )
        out, err = io.StringIO(), io.StringIO()
        assert migrate.main(cluster.migrate_env(), out=out, err=err) == 0, err.getvalue()
        yield cluster
    finally:
        control.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
        )
        for role_name in (cleanup_role, runtime_role):
            control.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))
        control.close()


async def _seed_book_with_export(
    cluster: _WorkbenchPgCluster, *, suffix: str
) -> tuple[str, str, ExportJob]:
    uow = PostgresVersionUnitOfWork(cluster.runtime_dsn, schema=cluster.schema)
    versions = WorkbenchVersions(uow)
    books = WorkbenchBooks(PostgresBooks(uow))
    units = WorkbenchRenderUnits(PostgresRenderUnits(uow))
    exports = WorkbenchExports(PostgresExports(uow))

    project = await versions.create_project(
        workspace_id=WORKSPACE,
        name=f"项目-{suffix}",
        idempotency_key=f"proj-{suffix}",
    )
    book = await books.create_book(
        project_id=project.id,
        workspace_id=WORKSPACE,
        title=f"有声书-{suffix}",
        key=f"book-{suffix}",
    )
    chapter = await books.create_chapter(
        book_id=book.id,
        workspace_id=WORKSPACE,
        ordinal=0,
        title="第一章",
        text="测试音频段落。",
        key=f"chap-{suffix}",
    )
    unit = await units.create_unit(
        workspace_id=WORKSPACE,
        chapter_id=chapter.id,
        ordinal=0,
        text="测试音频段落。",
        voice_id="voice_demo",
        voice_revision=1,
        model="tts-quality",
        model_binding_id="binding_demo",
        model_binding_revision=3,
        key=f"unit-{suffix}",
    )
    refreshed_book = await books.get_book(book_id=book.id, workspace_id=WORKSPACE)
    export = await exports.create_export(
        workspace_id=WORKSPACE,
        book_id=book.id,
        export_format="zip",
        expected_casting_revision=refreshed_book.casting_revision,
        unit_ids=[unit.id],
        key=f"exp-{suffix}",
    )
    return project.id, book.id, export


async def test_red_line_iii_and_workbench_startup_column_grant_parity(
    wb_pg: _WorkbenchPgCluster,
) -> None:
    raw_role_grants = _ROLE_GRANTS_JSON.read_text(encoding="utf-8")
    assert "workbench" not in raw_role_grants.lower()
    assert "export_jobs" not in raw_role_grants.lower()

    settings = wb_pg.settings()
    await check_database(settings)
    await check_cleanup_identity(settings)

    # Revoking UPDATE on one of the 4 new mutable lease columns turns check_database red.
    with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
        owner.execute(
            sql.SQL("REVOKE UPDATE (claim_version) ON {}.export_jobs FROM {}").format(
                sql.Identifier(wb_pg.schema), sql.Identifier(wb_pg.runtime_role)
            )
        )
    try:
        with pytest.raises(RuntimeStartupError, match="export_jobs\\.claim_version"):
            await check_database(settings)
    finally:
        with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
            owner.execute(
                sql.SQL("GRANT UPDATE (claim_version) ON {}.export_jobs TO {}").format(
                    sql.Identifier(wb_pg.schema), sql.Identifier(wb_pg.runtime_role)
                )
            )
    await check_database(settings)


async def test_controlled_v12_to_v13_migration_backfills_deterministic_buckets(
    wb_pg: _WorkbenchPgCluster,
) -> None:
    _, _, export = await _seed_book_with_export(wb_pg, suffix="v12-upgrade")
    expected_bucket = export_bucket_no(export.id)

    # Downgrade table shape in-place to revision 12 (pre-S3.2) with the live row intact.
    with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
        s = sql.Identifier(wb_pg.schema)
        owner.execute(sql.SQL("DROP INDEX IF EXISTS {}.export_jobs_dispatch_idx").format(s))
        owner.execute(
            sql.SQL(
                "ALTER TABLE {}.export_jobs "
                "DROP COLUMN bucket_no, "
                "DROP COLUMN claim_owner_id, "
                "DROP COLUMN claim_version, "
                "DROP COLUMN claim_until, "
                "DROP COLUMN attempt_no"
            ).format(s)
        )
        owner.execute(
            sql.SQL("UPDATE {}.runtime_schema_revision SET revision = {}").format(
                s, sql.Literal(EXPORT_LEASE_UPGRADE_FROM_REVISION)
            )
        )

    out, err = io.StringIO(), io.StringIO()
    assert migrate.main(wb_pg.migrate_env(), out=out, err=err) == 0, err.getvalue()
    assert f"upgraded workbench schema {wb_pg.schema} from revision 12 to 13" in out.getvalue()

    with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
        row = owner.execute(
            sql.SQL(
                "SELECT bucket_no, claim_owner_id, claim_version, claim_until, attempt_no "
                "FROM {}.export_jobs WHERE id = %s"
            ).format(sql.Identifier(wb_pg.schema)),
            (export.id,),
        ).fetchone()
        rev = owner.execute(
            sql.SQL("SELECT revision FROM {}.runtime_schema_revision").format(
                sql.Identifier(wb_pg.schema)
            )
        ).fetchone()
    assert row == (expected_bucket, None, 0, None, 0)
    assert rev == (SCHEMA_REVISION,)
    await check_database(wb_pg.settings())


async def test_counterexample_1_gc_split_brain_lease_takeover_cas_and_staging_cleanup(
    wb_pg: _WorkbenchPgCluster,
) -> None:
    project_id, _, export = await _seed_book_with_export(wb_pg, suffix="split-brain")
    uow = PostgresVersionUnitOfWork(wb_pg.runtime_dsn, schema=wb_pg.schema)
    store = PostgresExports(uow)
    zone = _InMemoryStagingZone()

    worker_a_staged = asyncio.Event()
    resume_worker_a = asyncio.Event()

    class _PausingZone(_InMemoryStagingZone):
        def __init__(self, backing: _InMemoryStagingZone, *, pause_attempt: int) -> None:
            super().__init__()
            self._backing = backing
            self._pause_attempt = pause_attempt

        async def put(self, *, key: str, body: BytesIO, length: int) -> None:
            await self._backing.put(key=key, body=body, length=length)
            if self._pause_attempt == 1 and not worker_a_staged.is_set():
                # Pause Worker A after staging + content PUT and right before CAS complete_export!
                worker_a_staged.set()
                await resume_worker_a.wait()

        async def put_staging(self, *, key: str, body: BytesIO, length: int) -> None:
            await self._backing.put_staging(key=key, body=body, length=length)

        async def delete_staging_prefix(self, *, prefix: str) -> int:
            return await self._backing.delete_staging_prefix(prefix=prefix)

    class _BundleProducer:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        async def produce_export(self, job: ExportJob, *, report: Any) -> ProducedExport:
            await report(1)
            return ProducedExport(content=self._payload, media_type="application/zip")

    worker_a = ExportWorker(
        store,
        _PausingZone(zone, pause_attempt=1),
        _BundleProducer(ZIP_A),
        export_validator(),
        owner_id="worker-a",
        lease_ttl_seconds=300,
        heartbeat_interval_seconds=0,
    )
    worker_b = ExportWorker(
        store,
        zone,
        _BundleProducer(ZIP_B),
        export_validator(),
        owner_id="worker-b",
        lease_ttl_seconds=300,
        heartbeat_interval_seconds=0,
    )

    task_a = asyncio.create_task(worker_a.run_once(limit=4))
    await asyncio.wait_for(worker_a_staged.wait(), timeout=10)

    # Verify Worker A locked workbench.keyed_locks(bucket_no) and wrote attempt-1 staging.
    expected_bucket = Decimal(export_bucket_no(export.id))
    assert staging_attempt_key(export.id, 1) in zone.staging
    with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
        lock_row = owner.execute(
            sql.SQL("SELECT bucket_no FROM {}.keyed_locks WHERE bucket_no = %s").format(
                sql.Identifier(wb_pg.schema)
            ),
            (expected_bucket,),
        ).fetchone()
        assert lock_row == (expected_bucket,)
        lease_row = owner.execute(
            sql.SQL(
                "SELECT claim_owner_id, claim_version, attempt_no, status "
                "FROM {}.export_jobs WHERE id = %s"
            ).format(sql.Identifier(wb_pg.schema)),
            (export.id,),
        ).fetchone()
        assert lease_row == ("worker-a", 1, 1, "running")

        # Expire Worker A's claim_until to simulate a GC pause > 300s TTL.
        owner.execute(
            sql.SQL(
                "UPDATE {}.export_jobs SET claim_until = clock_timestamp() - interval '10 seconds' "
                "WHERE id = %s"
            ).format(sql.Identifier(wb_pg.schema)),
            (export.id,),
        )

    # Worker B takes over (attempt_no=2, claim_version=2), writes attempt-2, and commits succeeded.
    assert await worker_b.run_once(limit=4) == 1
    assert staging_attempt_key(export.id, 2) in zone.staging_write_history

    settled_b = await WorkbenchExports(store).get_export(
        export_id=export.id, workspace_id=WORKSPACE
    )
    assert settled_b.status == "succeeded"
    assert settled_b.artifact is not None
    artifact_b_id = settled_b.artifact.id
    assert zone.objects[f"{project_id}/exports/{export.id}/{artifact_b_id}"] == ZIP_B
    # Worker B's terminal cleanup removed staging/exports/<id>/attempt-*!
    assert zone.staging == {}

    # Seed attempt-1 staging again as if Worker A flushed late, then resume Worker A's CAS commit.
    zone.staging[staging_attempt_key(export.id, 1)] = b"late-worker-a-staging"
    resume_worker_a.set()
    assert await asyncio.wait_for(task_a, timeout=10) == 1

    # Worker A's CAS (id, status='running', claim_version=1, attempt_no=1) got rowcount == 0:
    # Worker B's succeeded artifact and status remain untouched, and attempt-1 staging is deleted!
    final_job = await WorkbenchExports(store).get_export(
        export_id=export.id, workspace_id=WORKSPACE
    )
    assert final_job.status == "succeeded"
    assert final_job.artifact is not None
    assert final_job.artifact.id == artifact_b_id
    assert final_job.artifact.sha256 == "sha256:" + hashlib.sha256(ZIP_B).hexdigest()
    assert zone.staging == {}

    # Also verify 4th terminal state (`expired`) cleans up any staging remnant.
    zone.staging[staging_attempt_key(export.id, 2)] = b"remnant-before-expiry"
    expired_job = await worker_b.expire_export(export_id=export.id)
    assert expired_job.status == "expired"
    assert zone.staging == {}


async def test_poison_pill_max_attempts_3_fails_without_rerun_and_expired_cancelling_converges(
    wb_pg: _WorkbenchPgCluster,
) -> None:
    _, _, poison_export = await _seed_book_with_export(wb_pg, suffix="poison")
    _, _, cancelling_export = await _seed_book_with_export(wb_pg, suffix="cancelling")

    uow = PostgresVersionUnitOfWork(wb_pg.runtime_dsn, schema=wb_pg.schema)
    store = PostgresExports(uow)
    zone = _InMemoryStagingZone()
    producer_invocations: list[str] = []

    class _TrackingProducer:
        async def produce_export(self, job: ExportJob, *, report: Any) -> ProducedExport:
            producer_invocations.append(job.id)
            await report(1)
            return ProducedExport(content=ZIP_A, media_type="application/zip")

    # Simulate 3 consecutive lease expirations on poison_export, and an expired cancelling job.
    for expected_attempt in range(1, EXPORT_MAX_ATTEMPTS + 1):
        batch = await store.claim_export_leases(
            owner_id=f"crashed-worker-{expected_attempt}",
            limit=4,
            lease_ttl_seconds=300,
        )
        poison_claim = next(c for c in batch.claimed if c.job.id == poison_export.id)
        assert poison_claim.attempt_no == expected_attempt
        zone.staging[staging_attempt_key(poison_export.id, expected_attempt)] = b"orphan-attempt"
        if expected_attempt == EXPORT_MAX_ATTEMPTS:
            zone.staging[staging_attempt_key(cancelling_export.id, 1)] = b"orphan-cancelling"
            await store.cancel_export(export_id=cancelling_export.id, workspace_id=WORKSPACE)
        with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
            owner.execute(
                sql.SQL(
                    "UPDATE {}.export_jobs "
                    "SET claim_until = clock_timestamp() - interval '5 seconds' "
                    "WHERE id = %s"
                ).format(sql.Identifier(wb_pg.schema)),
                (poison_export.id,),
            )
            if expected_attempt == EXPORT_MAX_ATTEMPTS:
                owner.execute(
                    sql.SQL(
                        "UPDATE {}.export_jobs "
                        "SET claim_until = clock_timestamp() - interval '5 seconds' "
                        "WHERE id = %s"
                    ).format(sql.Identifier(wb_pg.schema)),
                    (cancelling_export.id,),
                )

    # 4th scan: poison_export has attempt_no == 3 >= 3 -> directly failed without calling producer!
    # cancelling_export (expired while cancelling) converges to cancelled and cleans staging!
    worker = ExportWorker(
        store,
        zone,
        _TrackingProducer(),
        export_validator(),
        owner_id="guardian-worker",
    )
    settled = await worker.run_once(limit=4)
    assert settled == 2
    assert producer_invocations == []
    assert zone.staging == {}

    service = WorkbenchExports(store)
    failed_poison = await service.get_export(export_id=poison_export.id, workspace_id=WORKSPACE)
    assert failed_poison.status == "failed"
    assert failed_poison.error is not None
    assert failed_poison.error.code == "export_lease_attempts_exhausted"
    assert failed_poison.error.retryable is False

    with psycopg.connect(wb_pg.owner_dsn, autocommit=True) as owner:
        raw_err = owner.execute(
            sql.SQL("SELECT error, attempt_no FROM {}.export_jobs WHERE id = %s").format(
                sql.Identifier(wb_pg.schema)
            ),
            (poison_export.id,),
        ).fetchone()
    assert raw_err is not None
    assert raw_err[0]["code"] == "export_lease_attempts_exhausted"
    assert raw_err[0]["attempt_no"] == 3
    assert raw_err[1] == 3

    settled_cancel = await service.get_export(
        export_id=cancelling_export.id, workspace_id=WORKSPACE
    )
    assert settled_cancel.status == "cancelled"
    assert settled_cancel.artifact is None
    assert settled_cancel.error is None


async def test_standalone_workbench_worker_barrier_and_embedded_workers_false_isolation(
    wb_pg: _WorkbenchPgCluster,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, export = await _seed_book_with_export(wb_pg, suffix="standalone-worker")
    zone = _InMemoryStagingZone()

    class _SimpleProducer:
        def __init__(self) -> None:
            self.called = 0

        async def produce_export(self, job: ExportJob, *, report: Any) -> ProducedExport:
            self.called += 1
            await report(1)
            return ProducedExport(content=ZIP_A, media_type="application/zip")

    producer = _SimpleProducer()

    # 1. HTTP workbench-api with default embedded_workers=False does NOT run background loops.
    api_settings = wb_pg.settings(
        export_interval_seconds=0.05,
        speech_base_url="http://127.0.0.1:59999",
        object_endpoint="http://127.0.0.1:59998",
        object_bucket="synthetic-bucket",
        object_access_key=SecretStr("synthetic-access"),
        object_secret_key=SecretStr("synthetic-object-secret"),
    )
    assert api_settings.embedded_workers is False
    monkeypatch.setattr(
        "speechnexus_backend.workbench.runtime._object_zone",
        lambda _s: zone,
    )
    app = create_runtime_app(api_settings, export_producer=producer)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client,
    ):
        await asyncio.sleep(0.15)
        resp = await client.get(f"/v1/workbench/exports/{export.id}")
        assert resp.status_code == 200
        assert resp.json()["status"] == "queued"
    assert producer.called == 0

    # 2. Queue a project deletion so the deletion ledger owes replay before worker starts.
    uow = PostgresVersionUnitOfWork(wb_pg.runtime_dsn, schema=wb_pg.schema)
    versions = WorkbenchVersions(uow)
    to_delete = await versions.create_project(
        workspace_id=WORKSPACE,
        name="待擦除项目",
        idempotency_key="proj-worker-barrier",
    )
    deletions = WorkbenchDeletions(
        PostgresDeletionUnitOfWork(uow, meetings=True, owned=PostgresOwnedDeletionCatalog()),
        digest_plan=plan_digest,
    )
    plan = await deletions.preview(
        workspace_id=WORKSPACE,
        target=DeletionTarget("workbench", "project", to_delete.id, to_delete.metadata_revision),
        mode="cascade",
        key="plan-worker-barrier",
    )
    accepted_del = await deletions.accept(
        workspace_id=WORKSPACE,
        plan_id=plan.id,
        expected_revision=1,
        digest=plan_digest(plan),
        targets=plan.confirmed_targets,
        key="del-worker-barrier",
    )

    monkeypatch.setattr(
        workbench_worker,
        "_build_object_zone",
        lambda _s: zone,
    )

    # 2a. Simulated failure inside WorkbenchRecovery.run() blocks claiming any export!
    real_recovery_run = WorkbenchRecovery.run

    async def fail_recovery(_self: WorkbenchRecovery) -> tuple[str, ...]:
        raise RecoveryIncompleteError("simulated recovery barrier failure")

    monkeypatch.setattr(WorkbenchRecovery, "run", fail_recovery)
    with pytest.raises(RecoveryIncompleteError):
        await workbench_worker.run_workbench_worker(
            api_settings,
            once=True,
            export_producer=producer,
            owner_id="standalone-worker-1",
        )
    assert producer.called == 0

    # 2b. Restoring real recovery replays the deletion ledger AND settles the queued export!
    monkeypatch.setattr(WorkbenchRecovery, "run", real_recovery_run)
    await workbench_worker.run_workbench_worker(
        api_settings,
        once=True,
        export_producer=producer,
        owner_id="standalone-worker-1",
    )
    assert producer.called == 1
    settled_export = await WorkbenchExports(PostgresExports(uow)).get_export(
        export_id=export.id, workspace_id=WORKSPACE
    )
    assert settled_export.status == "succeeded"
    settled_deletion = await deletions.get(WORKSPACE, accepted_del.id)
    assert settled_deletion.result is not None
    assert zone.staging == {}


async def test_postgres_exports_lifecycle_renewal_download_and_legacy_compat(
    wb_pg: _WorkbenchPgCluster,
) -> None:
    from datetime import UTC, datetime

    from speechnexus_backend.workbench.application.downloads import DownloadError
    from speechnexus_backend.workbench.application.export_worker import ExportLeaseLostError
    from speechnexus_backend.workbench.application.versions import (
        IdempotencyConflictError,
        ResourceNotFoundError,
    )
    from speechnexus_backend.workbench.domain.exports import (
        ExportArtifact,
        ExportError,
        ExportStateConflictError,
    )
    from speechnexus_backend.workbench.domain.versions import (
        InvalidVersionChangeError,
        RevisionConflictError,
    )

    uow = PostgresVersionUnitOfWork(wb_pg.runtime_dsn, schema=wb_pg.schema)
    versions = WorkbenchVersions(uow)
    books = WorkbenchBooks(PostgresBooks(uow))
    units = WorkbenchRenderUnits(PostgresRenderUnits(uow))
    store = PostgresExports(uow)
    service = WorkbenchExports(store)

    project = await versions.create_project(
        workspace_id=WORKSPACE, name="完整路径项目", idempotency_key="proj-full-exports"
    )
    empty_book = await books.create_book(
        project_id=project.id, workspace_id=WORKSPACE, title="空有声书", key="book-empty"
    )
    with pytest.raises(InvalidVersionChangeError, match="empty workbench export"):
        await service.create_export(
            workspace_id=WORKSPACE,
            book_id=empty_book.id,
            export_format="zip",
            expected_casting_revision=empty_book.casting_revision,
            key="exp-empty",
        )

    made_book = await books.create_book(
        project_id=project.id, workspace_id=WORKSPACE, title="双单元有声书", key="book-full"
    )
    chap = await books.create_chapter(
        book_id=made_book.id,
        workspace_id=WORKSPACE,
        ordinal=0,
        title="第一章",
        text="段落一。段落二。",
        key="chap-full",
    )
    u0 = await units.create_unit(
        workspace_id=WORKSPACE,
        chapter_id=chap.id,
        ordinal=0,
        text="段落一。",
        voice_id="voice_demo",
        voice_revision=1,
        model="tts-quality",
        model_binding_id="binding_demo",
        model_binding_revision=3,
        key="unit-full-0",
    )
    u1 = await units.create_unit(
        workspace_id=WORKSPACE,
        chapter_id=chap.id,
        ordinal=1,
        text="段落二。",
        voice_id="voice_demo",
        voice_revision=1,
        model="tts-quality",
        model_binding_id="binding_demo",
        model_binding_revision=3,
        key="unit-full-1",
    )
    cur_book = await books.get_book(book_id=made_book.id, workspace_id=WORKSPACE)

    with pytest.raises(RevisionConflictError):
        await service.create_export(
            workspace_id=WORKSPACE,
            book_id=made_book.id,
            export_format="zip",
            expected_casting_revision=cur_book.casting_revision + 99,
            key="exp-bad-rev",
        )
    with pytest.raises(ResourceNotFoundError):
        await service.create_export(
            workspace_id=WORKSPACE,
            book_id=made_book.id,
            export_format="zip",
            expected_casting_revision=cur_book.casting_revision,
            unit_ids=["unit_missing"],
            key=None,
        )

    # Selected unit_ids + idempotent replay + conflict
    exp1 = await service.create_export(
        workspace_id=WORKSPACE,
        book_id=made_book.id,
        export_format="zip",
        expected_casting_revision=cur_book.casting_revision,
        unit_ids=[u0.id],
        key="exp-sel-1",
    )
    assert (
        await service.create_export(
            workspace_id=WORKSPACE,
            book_id=made_book.id,
            export_format="zip",
            expected_casting_revision=cur_book.casting_revision,
            unit_ids=[u0.id],
            key="exp-sel-1",
        )
        == exp1
    )
    with pytest.raises(IdempotencyConflictError):
        await service.create_export(
            workspace_id=WORKSPACE,
            book_id=made_book.id,
            export_format="mp3",
            expected_casting_revision=cur_book.casting_revision,
            unit_ids=[u0.id],
            key="exp-sel-1",
        )

    # Download before completion -> download_not_ready
    with pytest.raises(DownloadError):
        await store.download_content(export_id=exp1.id, workspace_id=WORKSPACE)

    # Lease claim + renew_export_lease + fenced fail_export + stale lease refusal
    batch = await store.claim_export_leases(owner_id="renew-worker", limit=4, lease_ttl_seconds=300)
    claim1 = next(c for c in batch.claimed if c.job.id == exp1.id)
    renewed_until = await store.renew_export_lease(
        export_id=exp1.id,
        claim_owner_id="renew-worker",
        claim_version=claim1.claim_version,
        attempt_no=claim1.attempt_no,
    )
    assert renewed_until >= claim1.claim_until
    with pytest.raises(ExportLeaseLostError):
        await store.renew_export_lease(
            export_id=exp1.id,
            claim_owner_id="renew-worker",
            claim_version=claim1.claim_version + 9,
            attempt_no=claim1.attempt_no,
        )
    with pytest.raises(ExportLeaseLostError):
        await store.fail_export(
            export_id=exp1.id,
            error=ExportError("unavailable", "stale", True),
            claim_version=claim1.claim_version + 9,
            attempt_no=claim1.attempt_no,
        )
    failed1 = await store.fail_export(
        export_id=exp1.id,
        error=ExportError("unavailable", "fenced failure", True),
        claim_version=claim1.claim_version,
        attempt_no=claim1.attempt_no,
    )
    assert failed1.status == "failed"

    # Fenced cancel settlement
    exp2 = await service.create_export(
        workspace_id=WORKSPACE,
        book_id=made_book.id,
        export_format="zip",
        expected_casting_revision=cur_book.casting_revision,
        unit_ids=[u1.id],
        key="exp-sel-2",
    )
    batch2 = await store.claim_export_leases(
        owner_id="cancel-worker", limit=4, lease_ttl_seconds=300
    )
    claim2 = next(c for c in batch2.claimed if c.job.id == exp2.id)
    cancelling2, changed2 = await service.cancel_export(export_id=exp2.id, workspace_id=WORKSPACE)
    assert (cancelling2.status, changed2) == ("cancelling", True)
    _, changed_again = await service.cancel_export(export_id=exp2.id, workspace_id=WORKSPACE)
    assert changed_again is False
    with pytest.raises(ExportLeaseLostError):
        await store.settle_cancel_export(
            export_id=exp2.id,
            claim_version=claim2.claim_version + 9,
            attempt_no=claim2.attempt_no,
        )
    cancelled2 = await store.settle_cancel_export(
        export_id=exp2.id,
        claim_version=claim2.claim_version,
        attempt_no=claim2.attempt_no,
    )
    assert cancelled2.status == "cancelled"

    # Legacy claim_queued_exports + unfenced transitions + download_content + LostCompletionReply
    exp3 = await service.create_export(
        workspace_id=WORKSPACE,
        book_id=made_book.id,
        export_format="zip",
        expected_casting_revision=cur_book.casting_revision,
        key="exp-legacy-3",
    )
    claimed_legacy = await store.claim_queued_exports(limit=4)
    assert [j.id for j in claimed_legacy] == [exp3.id]
    await service.record_export_progress(export_id=exp3.id, completed=2)
    art3 = ExportArtifact(
        id="art_3",
        export_id=exp3.id,
        manifest_revision=exp3.manifest_revision,
        media_type="application/zip",
        bytes=len(ZIP_A),
        sha256="sha256:" + hashlib.sha256(ZIP_A).hexdigest(),
        created_at=datetime.now(UTC),
    )

    class _LegacyOverrideStore(PostgresExports):
        async def complete_export(
            self,
            *,
            export_id: str,
            artifact: Any,
            claim_version: int | None = None,
            attempt_no: int | None = None,
        ) -> ExportJob:
            return await super().complete_export(
                export_id=export_id,
                artifact=artifact,
                claim_version=claim_version,
                attempt_no=attempt_no,
            )

    done3 = await _LegacyOverrideStore(uow).complete_export(export_id=exp3.id, artifact=art3)
    assert done3.status == "succeeded"
    dl = await store.download_content(export_id=exp3.id, workspace_id=WORKSPACE)
    assert dl.key == f"{project.id}/exports/{exp3.id}/art_3"
    with pytest.raises(ExportStateConflictError):
        await service.cancel_export(export_id=exp3.id, workspace_id=WORKSPACE)
    await service.expire_export(export_id=exp3.id)
    with pytest.raises(DownloadError):
        await store.download_content(export_id=exp3.id, workspace_id=WORKSPACE)
