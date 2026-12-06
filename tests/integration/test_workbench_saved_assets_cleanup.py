"""Project cleanup erases its own object prefix after the row commit, and on retry."""

from __future__ import annotations

import asyncio
import io
import os
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from minio import Minio
from minio.commonconfig import ENABLED
from minio.datatypes import Object
from minio.versioningconfig import VersioningConfig
from psycopg import sql
from tests.integration.test_workbench_deletion_cleanup import Cleanup
from tests.integration.test_workbench_deletion_cleanup import cleanup as cleanup
from tests.integration.test_workbench_deletions_postgres import content, service, target
from tests.integration.test_workbench_versions_postgres import Store
from tests.integration.test_workbench_versions_postgres import store as store

from speechnexus_backend.workbench.application.saved_assets import ObjectZoneUnavailableError
from speechnexus_backend.workbench.domain.deletion import DeletionTarget
from speechnexus_backend.workbench.domain.saved_assets import (
    project_object_prefix,
    saved_object_key,
)
from speechnexus_backend.workbench.infrastructure.deletion_codec import (
    deletion_payload,
    plan_digest,
)
from speechnexus_backend.workbench.infrastructure.minio_object_zone import MinioObjectZone
from speechnexus_backend.workbench.infrastructure.postgres_deletion_cleanup import (
    PostgresDeletionCleanup,
)
from speechnexus_backend.workbench.infrastructure.postgres_versions import PostgresVersionUnitOfWork
from speechnexus_backend.workbench.infrastructure.saved_assets_schema import (
    grant_saved_assets_cleanup_sql,
    saved_assets_migration_sql,
)

pytestmark = pytest.mark.integration
DIGEST = "sha256:" + "d" * 64
CONTENT = b"synthetic committed copy"
BUCKET = "speechnexus-workbench-saved"


@pytest.fixture
async def assets_store(store: Store, cleanup: Cleanup) -> AsyncIterator[Store]:
    """The shared partial fixture plus the module-owned saved-asset fragment."""
    async with await psycopg.AsyncConnection.connect(store.owner_dsn, autocommit=True) as owner:
        await owner.execute(saved_assets_migration_sql(store.schema))
        # This partial fixture owns versions/deletion/saved-assets only. Full runtime
        # composition, including meeting grants, is verified by the recovery tests.
        await owner.execute(grant_saved_assets_cleanup_sql(store.schema, store.role + "_cleanup"))
    yield store


@dataclass
class Zone:
    """Records each prefix and whether the deletion transaction was already committed."""

    deletion_id: str = ""
    dsn: str = field(repr=False, default="")
    schema: str = ""
    prefixes: list[str] = field(default_factory=list)
    committed: list[bool] = field(default_factory=list)

    async def put(self, **kw: Any) -> None:
        raise AssertionError("project cleanup never writes objects")

    async def erase_prefix(self, *, prefix: str) -> int:
        self.prefixes.append(prefix)
        if self.dsn:
            # A separate connection only sees the row once the erasing transaction has
            # committed, so object I/O inside that transaction would be observed here.
            async with await psycopg.AsyncConnection.connect(self.dsn, autocommit=True) as other:
                row = await (
                    await other.execute(
                        sql.SQL(
                            "SELECT completed_at FROM {}.deletion_outbox WHERE deletion_id = %s"
                        ).format(sql.Identifier(self.schema)),
                        (self.deletion_id,),
                    )
                ).fetchone()
            self.committed.append(row is not None and row[0] is not None)
        return 1


@dataclass
class Objects:
    zone: MinioObjectZone
    client: Minio
    bucket: str = BUCKET
    versioned: bool = False

    def names(self, project_id: str) -> list[str]:
        prefix = f"saved/{project_object_prefix(project_id)}"
        return sorted(
            item.object_name for item in self.client.list_objects(self.bucket, prefix=prefix)
        )

    def versions(self, project_id: str) -> list[Object]:
        return list(
            self.client.list_objects(
                self.bucket,
                prefix=f"saved/{project_object_prefix(project_id)}",
                include_version=True,
                recursive=True,
            )
        )


@pytest.fixture(params=[False, True], ids=["unversioned", "versioned"])
def objects(request: pytest.FixtureRequest) -> Iterator[Objects]:
    endpoint = os.environ.get("SPEECHNEXUS_TEST_MINIO_ENDPOINT")
    access = os.environ.get("SPEECHNEXUS_TEST_MINIO_ACCESS_KEY")
    secret = os.environ.get("SPEECHNEXUS_TEST_MINIO_SECRET_KEY")
    assert endpoint and access and secret, "isolated MinIO service is required for object evidence"
    bucket = f"sn-workbench-{uuid4().hex}"
    zone = MinioObjectZone(endpoint, bucket, access, secret, prefix="saved")
    client = Minio(
        endpoint.replace("http://", "").replace("https://", ""),
        access_key=access,
        secret_key=secret,
        secure=endpoint.startswith("https://"),
    )
    client.make_bucket(bucket)
    try:
        if request.param:
            client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
        yield Objects(zone, client, bucket, request.param)
    finally:
        zone.close()
        for item in list(client.list_objects(bucket, recursive=True, include_version=True)):
            client.remove_object(bucket, item.object_name, version_id=item.version_id)
        client.remove_bucket(bucket)


async def accept(store: Store, project: Any) -> Any:
    app = service(store)
    plan = await app.preview(
        workspace_id=project.workspace_id, target=target(project), mode="cascade", key="plan-key"
    )
    return await app.accept(
        workspace_id=project.workspace_id,
        plan_id=plan.id,
        expected_revision=1,
        digest=plan_digest(plan),
        targets=plan.confirmed_targets,
        key="delete-key",
    )


async def test_project_cleanup_calls_object_erasure_once_per_attempt(
    assets_store: Store, cleanup: Cleanup
) -> None:
    project, _ = await content(assets_store)
    record = await accept(assets_store, project)
    zone = Zone(deletion_id=record.id, dsn=cleanup.dsn, schema=assets_store.schema)
    worker = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema), objects=zone
    )

    result = await worker.run(record.id)
    assert result is not None
    # The object half of the promise is recorded once the sweep finishes.
    assert zone.prefixes == [project_object_prefix(project.id)]
    # Row evidence commits before the object sweep: a peer connection already sees it.
    assert zone.committed == [True]
    # The sweep publishes its own evidence once it finishes, so a settled retry replays
    # the ledger without listing the prefix again: at-least-once is preserved by the
    # marker, not by repeating object I/O on every call.
    assert await worker.run(record.id) == result
    assert zone.prefixes == [project_object_prefix(project.id)]
    assert zone.committed == [True]
    # The object half carries its own evidence, so the owed set stays empty afterwards.
    async with await psycopg.AsyncConnection.connect(assets_store.owner_dsn) as owner:
        stamped = await (
            await owner.execute(
                sql.SQL(
                    "SELECT objects_erased_at IS NOT NULL FROM {}.deletion_outbox"
                    " WHERE deletion_id = %s"
                ).format(sql.Identifier(assets_store.schema)),
                (record.id,),
            )
        ).fetchone()
    assert stamped == (True,)


async def test_project_cleanup_removes_the_committed_object_bytes(
    assets_store: Store, cleanup: Cleanup, objects: Objects
) -> None:
    project, _ = await content(assets_store)
    other = await assets_store.app.create_project(
        workspace_id=project.workspace_id, name="独立副本", idempotency_key="create-other-project"
    )
    key = saved_object_key(project.id, DIGEST)
    retained_key = saved_object_key(other.id, DIGEST)
    await objects.zone.put(key=retained_key, body=io.BytesIO(CONTENT), length=len(CONTENT))
    await objects.zone.put(key=key, body=io.BytesIO(CONTENT), length=len(CONTENT))
    if objects.versioned:
        await objects.zone.put(key=key, body=io.BytesIO(CONTENT), length=len(CONTENT))
        hidden = f"{project.id}/hidden"
        await objects.zone.put(key=hidden, body=io.BytesIO(CONTENT), length=len(CONTENT))
        objects.client.remove_object(objects.bucket, f"saved/{hidden}")
        assert len(objects.versions(project.id)) == 4
    assert objects.names(project.id) == [f"saved/{key}"]
    record = await accept(assets_store, project)

    worker = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema), objects=objects.zone
    )
    result = await worker.run(record.id)
    assert result is not None
    assert objects.names(project.id) == []
    assert objects.versions(project.id) == []
    assert objects.names(other.id) == [f"saved/{retained_key}"]
    assert objects.client.stat_object(objects.bucket, f"saved/{retained_key}").size == len(CONTENT)
    assert await worker.run(record.id) == result
    async with await psycopg.AsyncConnection.connect(assets_store.owner_dsn) as owner:
        count = await (
            await owner.execute(
                sql.SQL("SELECT count(*) FROM {}.saved_assets").format(
                    sql.Identifier(assets_store.schema)
                )
            )
        ).fetchone()
    assert count == (0,)


async def test_public_completion_waits_for_object_erasure_and_recovers_after_failure(
    assets_store: Store, cleanup: Cleanup
) -> None:
    project, _ = await content(assets_store)
    record = await accept(assets_store, project)
    entered, release = asyncio.Event(), asyncio.Event()

    class PausedFailure(Zone):
        async def erase_prefix(self, *, prefix: str) -> int:
            await super().erase_prefix(prefix=prefix)
            entered.set()
            await release.wait()
            raise OSError("synthetic object erasure failure")

    zone = PausedFailure(deletion_id=record.id, dsn=cleanup.dsn, schema=assets_store.schema)
    worker = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema), objects=zone
    )
    attempt = asyncio.create_task(worker.run(record.id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        # A peer sees committed row erasure, but the public owner cannot yet claim
        # that the accepted content deletion is complete.
        current = await service(assets_store).get(project.workspace_id, record.id)
        assert zone.committed == [True]
        assert current.result is None
        assert deletion_payload(current)["cleanup_state"] == "pending"
    finally:
        release.set()
        with pytest.raises(OSError, match="synthetic object"):
            await attempt
    assert (await service(assets_store).get(project.workspace_id, record.id)).result is None
    assert await worker.pending(limit=2) == (record.id,)

    # Removing configuration cannot turn an outstanding object promise into success.
    without_zone = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema)
    )
    assert await without_zone.pending(limit=2) == (record.id,)
    with pytest.raises(ObjectZoneUnavailableError):
        await without_zone.run(record.id)
    assert (await service(assets_store).get(project.workspace_id, record.id)).result is None

    recovered_zone = Zone()
    recovered = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema), objects=recovered_zone
    )
    result = await recovered.run(record.id)
    assert result is not None
    assert recovered_zone.prefixes == [project_object_prefix(project.id)]
    assert (await service(assets_store).get(project.workspace_id, record.id)).result == result
    assert (
        deletion_payload(await service(assets_store).get(project.workspace_id, record.id))["status"]
        == "succeeded"
    )
    assert await recovered.pending(limit=2) == ()
    assert await recovered.run(record.id) == result
    assert recovered_zone.prefixes == [project_object_prefix(project.id)]


async def test_transcript_cleanup_with_objects_settles_without_erasing_project_objects(
    assets_store: Store, cleanup: Cleanup
) -> None:
    project, transcript = await content(assets_store)
    app = service(assets_store)
    plan = await app.preview(
        workspace_id=project.workspace_id,
        target=DeletionTarget("workbench", "transcript", transcript.id, transcript.head.number),
        mode="cascade",
        key="transcript-plan",
    )
    record = await app.accept(
        workspace_id=project.workspace_id,
        plan_id=plan.id,
        expected_revision=plan.revision,
        digest=plan_digest(plan),
        targets=plan.confirmed_targets,
        key="transcript-delete",
    )
    zone = Zone()
    worker = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema), objects=zone
    )
    result = await worker.run(record.id)
    assert result is not None
    assert zone.prefixes == []
    assert await worker.pending(limit=2) == ()
    assert (await app.get(project.workspace_id, record.id)).result == result
    assert await assets_store.app.get_project(project.id) == project
    # The object decision survives a fresh worker, rather than only process memory.
    restarted = PostgresDeletionCleanup(
        PostgresVersionUnitOfWork(cleanup.dsn, schema=assets_store.schema), objects=zone
    )
    assert await restarted.pending(limit=2) == ()
    assert await restarted.run(record.id) == result
    assert zone.prefixes == []

    # An existing prototype row ledger can predate the explicit no-object marker.
    # Its accepted transcript plan is sufficient to settle that inapplicable phase,
    # without rewriting the immutable ledger or touching the project's bytes.
    async with await psycopg.AsyncConnection.connect(assets_store.owner_dsn) as owner:
        await owner.execute(
            sql.SQL(
                "UPDATE {}.deletion_outbox SET objects_erased_at=NULL WHERE deletion_id=%s"
            ).format(sql.Identifier(assets_store.schema)),
            (record.id,),
        )
    assert await restarted.pending(limit=2) == (record.id,)
    assert (await app.get(project.workspace_id, record.id)).result is None
    assert await restarted.run(record.id) == result
    assert await restarted.pending(limit=2) == ()
    assert zone.prefixes == []
