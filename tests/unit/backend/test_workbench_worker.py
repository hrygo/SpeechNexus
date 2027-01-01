"""Unit tests for standalone workbench-worker and ExportWorker lease fencing (WS-2 S3.2)."""

from __future__ import annotations

import asyncio
import io
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any

import pytest
from pydantic import SecretStr

from speechnexus_backend.workbench.application.export_worker import (
    ExportClaimBatch,
    ExportLeaseClaim,
    ExportLeaseLostError,
    ExportWorker,
    ProducedExport,
    staging_attempt_key,
)
from speechnexus_backend.workbench.application.recovery import (
    RecoveryIncompleteError,
    WorkbenchRecovery,
)
from speechnexus_backend.workbench.domain.exports import (
    ExportArtifact,
    ExportError,
    ExportJob,
)
from speechnexus_backend.workbench.infrastructure.exports_schema import (
    UPDATABLE_COLUMNS,
    export_bucket_no,
)
from speechnexus_backend.workbench.runtime import _UPDATE_COLUMNS
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings
from speechnexus_backend.workers import workbench_worker
from tests.fake.content_writes import FakeContentWrites
from tests.fake.export_media import export_validator, synthetic_export_zip

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
CONTENT = synthetic_export_zip()

BASE_ENV = {
    "SPEECHNEXUS_WORKBENCH_DATABASE_URL": "postgresql://sn_wb_rt:secret@127.0.0.1:5432/workbench",
    "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL": (
        "postgresql://sn_wb_clean:secret@127.0.0.1:5432/workbench"
    ),
    "SPEECHNEXUS_WORKBENCH_DATABASE_SCHEMA": "workbench",
    "SPEECHNEXUS_WORKBENCH_WORKSPACE_ID": "workspace-unit",
    "SPEECHNEXUS_WORKBENCH_DEPLOYMENT_ID": "deployment-unit",
    "SPEECHNEXUS_WORKBENCH_CURSOR_KEY": "synthetic-32-character-cursor-key-only",
}


class _StagingZone:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.staging: dict[str, bytes] = {}
        self.deleted_prefixes: list[str] = []

    async def put(self, *, key: str, body: BytesIO, length: int) -> None:
        self.objects[key] = body.read(length)

    async def put_staging(self, *, key: str, body: BytesIO, length: int) -> None:
        self.staging[key] = body.read(length)

    async def delete_staging_prefix(self, *, prefix: str) -> int:
        self.deleted_prefixes.append(prefix)
        matched = [k for k in self.staging if k.startswith(prefix)]
        for key in matched:
            del self.staging[key]
        return len(matched)

    def close(self) -> None:
        return None


class _LeasedStore:
    def __init__(
        self,
        claim: ExportLeaseClaim,
        *,
        lose_lease_on_complete: bool = False,
        terminal_ids: tuple[str, ...] = (),
    ) -> None:
        self.content_writes = FakeContentWrites()
        self.claim = claim
        self.lose_lease_on_complete = lose_lease_on_complete
        self.terminal_ids = terminal_ids
        self.renewals = 0
        self.completed: list[ExportArtifact] = []
        self.expired: list[str] = []

    async def claim_queued_exports(self, *, limit: int) -> list[ExportJob]:
        return [self.claim.job]

    async def claim_export_leases(
        self,
        *,
        owner_id: str,
        limit: int,
        lease_ttl_seconds: int = 300,
    ) -> ExportClaimBatch:
        return ExportClaimBatch(
            claimed=(self.claim,),
            terminal_export_ids=self.terminal_ids,
        )

    async def renew_export_lease(
        self,
        *,
        export_id: str,
        claim_owner_id: str,
        claim_version: int,
        attempt_no: int,
        lease_ttl_seconds: int = 300,
    ) -> datetime:
        self.renewals += 1
        return NOW + timedelta(seconds=lease_ttl_seconds)

    async def record_export_progress(
        self,
        *,
        export_id: str,
        completed: int,
        claim_version: int | None = None,
        attempt_no: int | None = None,
        lease_ttl_seconds: int = 300,
    ) -> ExportJob:
        assert (claim_version, attempt_no) == (self.claim.claim_version, self.claim.attempt_no)
        updated = self.claim.job.record_progress(completed=completed, now=NOW)
        self.claim = replace(self.claim, job=updated)
        return updated

    async def complete_export(
        self,
        *,
        export_id: str,
        artifact: ExportArtifact,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ExportJob:
        if self.lose_lease_on_complete:
            raise ExportLeaseLostError
        done = self.claim.job.complete(artifact=artifact, now=NOW)
        self.claim = replace(self.claim, job=done)
        self.completed.append(artifact)
        return done

    async def fail_export(
        self,
        *,
        export_id: str,
        error: ExportError,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ExportJob:
        return self.claim.job

    async def settle_cancel_export(
        self,
        *,
        export_id: str,
        claim_version: int | None = None,
        attempt_no: int | None = None,
    ) -> ExportJob:
        return self.claim.job

    async def expire_export(self, *, export_id: str) -> ExportJob:
        self.expired.append(export_id)
        return self.claim.job.expire(now=NOW)


class _SlowProducer:
    def __init__(self, *, delay: float = 0.0) -> None:
        self.delay = delay

    async def produce_export(self, job: ExportJob, *, report: Any) -> ProducedExport:
        await report(1)
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        await report(2)
        return ProducedExport(content=CONTENT, media_type="application/zip")


def _sample_claim(export_id: str = "export_lease_1", attempt_no: int = 1) -> ExportLeaseClaim:
    running = ExportJob.create(
        export_id=export_id,
        book_id="book_demo",
        export_format="zip",
        manifest_revision=1,
        progress_total=2,
        now=NOW,
    ).start(now=NOW)
    return ExportLeaseClaim(
        job=running,
        bucket_no=export_bucket_no(export_id),
        claim_owner_id="worker-a",
        claim_version=attempt_no,
        claim_until=NOW + timedelta(seconds=300),
        attempt_no=attempt_no,
    )


def test_embedded_workers_defaults_to_false_and_grant_columns_match() -> None:
    settings = WorkbenchSettings(
        database_url=BASE_ENV["SPEECHNEXUS_WORKBENCH_DATABASE_URL"],
        database_schema="workbench",
        workspace_id="workspace-unit",
        deployment_id="deployment-unit",
        cursor_key=BASE_ENV["SPEECHNEXUS_WORKBENCH_CURSOR_KEY"],
    )
    assert settings.embedded_workers is False
    assert set(UPDATABLE_COLUMNS) == set(_UPDATE_COLUMNS["export_jobs"])
    assert {"claim_owner_id", "claim_version", "claim_until", "attempt_no"} <= set(
        UPDATABLE_COLUMNS
    )


async def test_leased_worker_renews_heartbeat_cleans_staging_on_success_and_expiry() -> None:
    claim = _sample_claim("export_ok", attempt_no=1)
    store = _LeasedStore(claim, terminal_ids=("export_poison_settled",))
    zone = _StagingZone()
    zone.staging["staging/exports/export_poison_settled/attempt-3"] = b"orphan"
    worker = ExportWorker(
        store,
        zone,
        _SlowProducer(delay=0.04),
        export_validator(),
        owner_id="worker-a",
        heartbeat_interval_seconds=0.01,
    )

    settled = await worker.run_once(limit=4)
    assert settled == 2
    assert store.renewals >= 1
    assert len(store.completed) == 1
    assert zone.staging == {}

    # Seed a late staging remnant before retention expiry to prove 4th terminal cleanup.
    zone.staging["staging/exports/export_ok/attempt-1"] = b"late"
    expired = await worker.expire_export(export_id="export_ok")
    assert expired.status == "expired"
    assert store.expired == ["export_ok"]
    assert zone.staging == {}


async def test_stale_worker_losing_cas_self_deletes_only_its_own_attempt_staging() -> None:
    claim = _sample_claim("export_race", attempt_no=1)
    store = _LeasedStore(claim, lose_lease_on_complete=True)
    zone = _StagingZone()
    # Peer worker B is concurrently staging attempt-2 under the same export_id.
    attempt2_key = staging_attempt_key("export_race", 2)
    zone.staging[attempt2_key] = b"active-peer-attempt-2"

    worker = ExportWorker(store, zone, _SlowProducer(), export_validator(), owner_id="worker-a")
    assert await worker.run_once(limit=4) == 1
    assert store.completed == []
    assert staging_attempt_key("export_race", 1) not in zone.staging
    assert zone.staging == {attempt2_key: b"active-peer-attempt-2"}


def test_workbench_worker_exits_non_zero_when_cleanup_dsn_is_missing() -> None:
    env = {k: v for k, v in BASE_ENV.items() if k != "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL"}
    out, err = io.StringIO(), io.StringIO()
    code = workbench_worker.main(["--once"], env=env, out=out, err=err)
    assert code == 1
    assert "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL" in err.getvalue()
    assert out.getvalue() == ""


def test_workbench_worker_exits_non_zero_when_runtime_and_cleanup_share_a_role() -> None:
    env = {
        **BASE_ENV,
        "SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL": BASE_ENV[
            "SPEECHNEXUS_WORKBENCH_DATABASE_URL"
        ],
    }
    out, err = io.StringIO(), io.StringIO()
    code = workbench_worker.main(["--once"], env=env, out=out, err=err)
    assert code == 1
    assert "distinct roles" in err.getvalue()


def test_workbench_worker_exits_non_zero_when_deletion_recovery_barrier_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed_work = False

    async def fake_verify(dsn: str, schema: str, *, label: str) -> None:
        return None

    async def failing_recovery(self: WorkbenchRecovery) -> tuple[str, ...]:
        raise RecoveryIncompleteError("deletion ledger owed beyond bound")

    async def spy_export_run_once(self: ExportWorker, *, limit: int = 4) -> int:
        nonlocal claimed_work
        claimed_work = True
        return 0

    monkeypatch.setattr(workbench_worker, "_verify_worker_identity", fake_verify)
    monkeypatch.setattr(WorkbenchRecovery, "run", failing_recovery)
    monkeypatch.setattr(ExportWorker, "run_once", spy_export_run_once)

    out, err = io.StringIO(), io.StringIO()
    code = workbench_worker.main(["--once"], env=BASE_ENV, out=out, err=err)
    assert code == 1
    assert claimed_work is False
    assert "RecoveryIncompleteError" in err.getvalue()


def test_workbench_worker_once_succeeds_after_clean_recovery_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    async def fake_verify(dsn: str, schema: str, *, label: str) -> None:
        events.append(f"verify:{label}")

    async def clean_recovery(self: WorkbenchRecovery) -> tuple[str, ...]:
        events.append("recovery")
        return ()

    monkeypatch.setattr(workbench_worker, "_verify_worker_identity", fake_verify)
    monkeypatch.setattr(WorkbenchRecovery, "run", clean_recovery)

    out, err = io.StringIO(), io.StringIO()
    code = workbench_worker.main(["--once"], env=BASE_ENV, out=out, err=err)
    assert code == 0, err.getvalue()
    assert events == ["verify:runtime", "verify:cleanup", "recovery"]
    assert "OK: workbench worker finished cleanly" in out.getvalue()


async def test_workbench_worker_daemon_loops_run_and_stop_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ticks: dict[str, int] = {
        "recovery": 0,
        "minutes": 0,
        "exports": 0,
        "settle": 0,
        "restore": 0,
    }

    async def fake_verify(dsn: str, schema: str, *, label: str) -> None:
        return None

    async def track_recovery(self: WorkbenchRecovery) -> tuple[str, ...]:
        ticks["recovery"] += 1
        return ()

    async def fake_queued_ids(self: Any, workspace_id: str, *, limit: int = 8) -> tuple[str, ...]:
        ticks["minutes"] += 1
        return ("task-1",)

    async def fake_execute(self: Any, task_id: str) -> None:
        return None

    async def fake_export_once(self: ExportWorker, *, limit: int = 4) -> int:
        ticks["exports"] += 1
        return 0

    async def fake_settle(self: Any, *, workspace_id: str, limit: int = 12) -> int:
        ticks["settle"] += 1
        return 0

    async def fake_restore(self: Any, *, workspace_id: str, limit: int = 12) -> int:
        ticks["restore"] += 1
        return 0

    from speechnexus_backend.workbench.application.minutes_tasks import MinutesTasks
    from speechnexus_backend.workbench.application.render_reconcile import RenderReconciler

    monkeypatch.setattr(workbench_worker, "_verify_worker_identity", fake_verify)
    monkeypatch.setattr(workbench_worker, "_build_object_zone", lambda _s: _StagingZone())
    monkeypatch.setattr(WorkbenchRecovery, "run", track_recovery)
    monkeypatch.setattr(MinutesTasks, "queued_ids", fake_queued_ids)
    monkeypatch.setattr(MinutesTasks, "execute", fake_execute)
    monkeypatch.setattr(ExportWorker, "run_once", fake_export_once)
    monkeypatch.setattr(RenderReconciler, "settle", fake_settle)
    monkeypatch.setattr(RenderReconciler, "restore_copies", fake_restore)

    http_loopback = "http:" + "//127.0.0.1"
    settings = WorkbenchSettings(
        database_url=SecretStr(BASE_ENV["SPEECHNEXUS_WORKBENCH_DATABASE_URL"]),
        cleanup_database_url=SecretStr(BASE_ENV["SPEECHNEXUS_WORKBENCH_CLEANUP_DATABASE_URL"]),
        database_schema="workbench",
        workspace_id="workspace-unit",
        deployment_id="deployment-unit",
        cursor_key=SecretStr(BASE_ENV["SPEECHNEXUS_WORKBENCH_CURSOR_KEY"]),
        speech_base_url=f"{http_loopback}:59999",
        object_endpoint=f"{http_loopback}:59998",
        object_bucket="synthetic-bucket",
        object_access_key=SecretStr("synthetic-access"),
        object_secret_key=SecretStr("synthetic-object-secret"),
        llm_endpoint=f"{http_loopback}:59997/v1/chat/completions",
        llm_model="synthetic-minutes-model",
        llm_qualification_reference="QUAL-UNIT-01",
        llm_api_key=SecretStr("synthetic-llm-key"),
        cleanup_interval_seconds=0.01,
        minutes_interval_seconds=0.01,
        export_interval_seconds=0.01,
        render_settle_interval_seconds=0.01,
    )
    stop_event = asyncio.Event()
    runner = asyncio.create_task(
        workbench_worker.run_workbench_worker(
            settings,
            once=False,
            stop=stop_event,
            export_producer=_SlowProducer(),
            owner_id="daemon-unit-worker",
        )
    )
    await asyncio.sleep(0.06)
    stop_event.set()
    await asyncio.wait_for(runner, timeout=5)
    assert ticks["recovery"] >= 2
    assert ticks["minutes"] >= 1
    assert ticks["exports"] >= 1
    assert ticks["settle"] >= 1
    assert ticks["restore"] >= 1
