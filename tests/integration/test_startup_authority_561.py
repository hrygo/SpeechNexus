"""Real-role startup authority for the five #561 runtimes; no skip counts as evidence."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from tests.integration.test_public_jobs_http import (
    ROOT,
    VARIABLE,
    JobSandbox,
    _body,
    _seed_binding,
)
from tests.support.binding_examples import binding_request
from tests.support.portable_pg import connect as portable_pg_connect
from tests.unit.backend.test_health import _settings

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.artifact_runtime import ArtifactRuntime, _verify_read_only
from speechnexus_backend.runtimes.binding_runtime import BindingAdminReaderRuntime, BindingRuntime
from speechnexus_backend.runtimes.job_runtime import JobRuntime, _verify_privileges
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.public_jobs import PublicJobs
from speechnexus_backend.speech.infrastructure.artifact_schema import (
    artifact_publisher_grants,
    artifact_reader_grants,
)
from speechnexus_backend.speech.infrastructure.binding_draft_schema import binding_draft_grants
from speechnexus_backend.speech.infrastructure.binding_publication_evidence_schema import (
    binding_admin_reader_grants,
)
from speechnexus_backend.speech.infrastructure.job_cancellation_fence_schema import (
    cancellation_not_submitted_grants,
    cancellation_reconciliation_grants,
    job_cancellation_fence_grants,
)
from speechnexus_backend.speech.infrastructure.job_schema import (
    deletion_plan_grants,
    job_dispatch_grants,
    job_runtime_grants,
)
from speechnexus_backend.speech.infrastructure.job_writer_columns import (
    JOB_WRITER_INSERT_COLUMNS,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.public_job_schema import public_job_grants
from speechnexus_backend.speech.infrastructure.public_job_submission_schema import (
    public_job_submission_grants,
)
from speechnexus_backend.speech.infrastructure.public_jobs_postgres import PostgresPublicJobs
from speechnexus_backend.speech.infrastructure.voice_draft_schema import voice_draft_grants
from speechnexus_backend.speech.interfaces.http.binding_ingress import CREATE_PATH
from speechnexus_backend.workbench.infrastructure.runtime_schema import (
    bootstrap_sql,
    runtime_grants_sql,
)
from speechnexus_backend.workbench.runtime import (
    RuntimeStartupError,
    check_cleanup_identity,
    check_database,
)
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings

pytestmark = pytest.mark.integration

ROLE_PASSWORD = "synthetic_startup_authority"
SUBJECT_PREFIX = "sn561_"


@pytest.fixture
def jobs_db() -> Iterator[JobSandbox]:
    """One freshly migrated schema with the documented minimum Job writer role."""
    url = os.environ.get(VARIABLE)
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not Job evidence")
    suffix = uuid.uuid4().hex[:12]
    schema, role = "sn_jobs_" + suffix, "sn_jobs_role_" + suffix
    engine = create_engine(
        url.replace("postgresql://", "postgresql+psycopg://", 1), poolclass=NullPool
    )
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["schema"] = schema
    try:
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
    finally:
        engine.dispose()
    admin = portable_pg_connect(url, autocommit=True, row_factory=dict_row)
    admin.execute(f'SET search_path TO "{schema}", pg_catalog')
    pool = None
    try:
        admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{ROLE_PASSWORD}'")
        for grant in (
            *job_runtime_grants(schema, role),
            *public_job_grants(schema, role),
            *voice_draft_grants(schema, role),
            *job_dispatch_grants(schema, role),
            *cancellation_reconciliation_grants(schema, role),
            *public_job_submission_grants(schema, role),
            *deletion_plan_grants(schema, role),
            f'GRANT SELECT ON "{schema}".admission_operations, "{schema}".coordination_jobs '
            f'TO "{role}"',
            f"GRANT UPDATE (claim_owner_id, claim_expires_at, claim_version, job_state) "
            f'ON "{schema}".coordination_jobs TO "{role}"',
            f"GRANT SELECT ON speech_workspaces, speech_publications, "
            f"speech_publication_heads, speech_catalog_state, speech_publication_retirements, "
            f"speech_binding_revisions, speech_assets, speech_pronunciation_revisions "
            f'TO "{role}"',
        ):
            admin.execute(grant)
        _seed_binding(admin)
        pool = speech_pool(
            make_conninfo(url, user=role, password=ROLE_PASSWORD),
            schema=schema,
            max_size=2,
            name="jobs-" + suffix,
        )
        pool.open()
        adapter = PostgresPublicJobs(pool, timeout_seconds=3)
        yield JobSandbox(url, schema, role, admin, PublicJobs(adapter, adapter), pool)
    finally:
        if pool is not None:
            pool.close()
        admin.execute(f'DROP OWNED BY "{role}"')
        admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        admin.close()


def _create_role(db: JobSandbox | WorkbenchSandbox, prefix: str) -> str:
    role = SUBJECT_PREFIX + prefix + "_" + uuid.uuid4().hex[:8]
    db.admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{ROLE_PASSWORD}'")
    return role


def _drop_role(db: JobSandbox | WorkbenchSandbox, role: str) -> None:
    db.admin.execute(f'DROP OWNED BY "{role}"')
    db.admin.execute(f'DROP ROLE IF EXISTS "{role}"')


def _connect(db: JobSandbox, role: str) -> psycopg.Connection[dict[str, Any]]:
    return portable_pg_connect(
        make_conninfo(db.url, user=role, password=ROLE_PASSWORD), row_factory=dict_row
    )


def _artifact_settings(db: JobSandbox, role: str) -> Settings:
    return _settings().model_copy(
        update={
            "database_schema": db.schema,
            "artifact_reader_database_url": SecretStr(
                make_conninfo(db.url, user=role, password=ROLE_PASSWORD)
            ),
            "object_storage_access_key": SecretStr("synthetic-access"),
            "object_storage_secret_key": SecretStr("synthetic-secret"),
        }
    )


def _job_settings(db: JobSandbox) -> Settings:
    return _settings().model_copy(
        update={
            "database_schema": db.schema,
            "job_writer_database_url": SecretStr(
                make_conninfo(db.url, user=db.role, password=ROLE_PASSWORD)
            ),
        }
    )


def _binding_settings(db: JobSandbox, *, writer: str | None, reader: str | None) -> Settings:
    return Settings(
        **{
            **_settings().model_dump(),
            "database_schema": db.schema,
            "binding_writer_database_url": None
            if writer is None
            else SecretStr(make_conninfo(db.url, user=writer, password=ROLE_PASSWORD)),
            "binding_admin_reader_database_url": None
            if reader is None
            else SecretStr(make_conninfo(db.url, user=reader, password=ROLE_PASSWORD)),
            "binding_receive_concurrency": 1,
            "binding_transaction_timeout_seconds": 1,
            "asset_allowed_hosts": ("testserver", "test", "127.0.0.1"),
        }
    )


# Each row is one authority the reader identity must never hold. The grants keep a
# single extra privilege on top of ``artifact_reader_grants`` so a column predicate
# cannot hide behind a granted table privilege.
ARTIFACT_MISGRANTS = (
    (
        "table-references",
        'GRANT REFERENCES ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold REFERENCES on speech_artifacts",
    ),
    (
        "table-trigger",
        'GRANT TRIGGER ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold TRIGGER on speech_artifacts",
    ),
    (
        "column-insert",
        'GRANT INSERT (media_type) ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold column INSERT on speech_artifacts",
    ),
    (
        "column-update",
        'GRANT UPDATE (media_type) ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold column UPDATE on speech_artifacts",
    ),
    (
        "column-references",
        'GRANT REFERENCES (media_type) ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold column REFERENCES on speech_artifacts",
    ),
    (
        "undeclared-table",
        'GRANT SELECT ON "{schema}".speech_jobs TO "{role}"',
        "undeclared table speech_jobs",
    ),
    (
        "undeclared-column",
        'GRANT SELECT (job_id) ON "{schema}".speech_jobs TO "{role}"',
        "undeclared table speech_jobs",
    ),
    (
        "schema-create",
        'GRANT CREATE ON SCHEMA "{schema}" TO "{role}"',
        "must not hold CREATE on schema",
    ),
)


@pytest.mark.parametrize(
    ("grant", "detail"),
    [(grant, detail) for _, grant, detail in ARTIFACT_MISGRANTS],
    ids=[case for case, _, _ in ARTIFACT_MISGRANTS],
)
def test_artifact_reader_startup_rejects_each_single_misgrant(
    jobs_db: JobSandbox, grant: str, detail: str
) -> None:
    role = _create_role(jobs_db, "art_bad")
    try:
        for statement in artifact_reader_grants(jobs_db.schema, role):
            jobs_db.admin.execute(statement)
        jobs_db.admin.execute(grant.format(schema=jobs_db.schema, role=role))
        with _connect(jobs_db, role) as connection, pytest.raises(ValueError, match=detail):
            _verify_read_only(connection, jobs_db.schema)
        runtime = ArtifactRuntime(_artifact_settings(jobs_db, role))
        with pytest.raises(ValueError, match="Artifact reader startup rejected"):
            runtime.open()
    finally:
        _drop_role(jobs_db, role)


def test_artifact_reader_schema_create_message_is_complete(jobs_db: JobSandbox) -> None:
    role = _create_role(jobs_db, "art_msg")
    try:
        for statement in artifact_reader_grants(jobs_db.schema, role):
            jobs_db.admin.execute(statement)
        jobs_db.admin.execute(f'GRANT CREATE ON SCHEMA "{jobs_db.schema}" TO "{role}"')
        with _connect(jobs_db, role) as connection, pytest.raises(ValueError) as caught:
            _verify_read_only(connection, jobs_db.schema)
        assert str(caught.value) == (
            f"Artifact reader must not hold CREATE on schema {jobs_db.schema}; "
            "revoke the schema CREATE grant"
        )
    finally:
        _drop_role(jobs_db, role)


def test_artifact_reader_minimum_role_reads_one_artifact(jobs_db: JobSandbox) -> None:
    role = _create_role(jobs_db, "art_ok")
    artifact_id = "artifact-561-" + uuid.uuid4().hex[:8]
    try:
        for statement in artifact_reader_grants(jobs_db.schema, role):
            jobs_db.admin.execute(statement)
        jobs_db.admin.execute(
            "INSERT INTO speech_artifacts (artifact_id, workspace_id, artifact_kind, "
            "artifact_state, media_type, bytes, sha256, object_key, storage_version_id, "
            "created_at_us) VALUES (%s, 'workspace-default', 'transcript', 'ready', "
            "'text/plain', 12, %s, %s, 'synthetic-version', 1700000000000000)",
            (artifact_id, "sha256:" + "a" * 64, "private/artifacts/" + artifact_id),
        )
        with _connect(jobs_db, role) as connection:
            _verify_read_only(connection, jobs_db.schema)
        runtime = ArtifactRuntime(_artifact_settings(jobs_db, role))
        try:
            runtime.open()
            assert runtime.service is not None
            record = runtime.service.metadata(artifact_id)
            assert record.artifact_id == artifact_id
            assert record.workspace_id == "workspace-default"
        finally:
            runtime.close()
    finally:
        _drop_role(jobs_db, role)


# The Job writer role is the fixture's documented minimum. One extra authority is
# layered on it per case, so the baseline grants never mask the rejected privilege.
JOB_MISGRANTS = (
    (
        "writable-table-references",
        'GRANT REFERENCES ON "{schema}".speech_jobs TO "{role}"',
        "must not hold REFERENCES on speech_jobs",
    ),
    (
        "writable-table-trigger",
        'GRANT TRIGGER ON "{schema}".speech_jobs TO "{role}"',
        "must not hold TRIGGER on speech_jobs",
    ),
    (
        "read-only-table-insert",
        'GRANT INSERT ON "{schema}".speech_workspaces TO "{role}"',
        "must not hold INSERT on speech_workspaces",
    ),
    (
        "column-writable-table-insert",
        'GRANT INSERT ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold INSERT on speech_artifacts",
    ),
    (
        "coordination-table-insert",
        'GRANT INSERT ON "{schema}".coordination_jobs TO "{role}"',
        "must not hold INSERT on coordination_jobs",
    ),
    (
        "admission-table-insert",
        'GRANT INSERT ON "{schema}".admission_operations TO "{role}"',
        "must not hold INSERT on admission_operations",
    ),
    (
        "reconciliation-table-insert",
        'GRANT INSERT ON "{schema}".speech_job_cancellation_reconciliations TO "{role}"',
        "must not hold INSERT on speech_job_cancellation_reconciliations",
    ),
    (
        "artifact-missing-insert-column",
        'REVOKE INSERT (media_type) ON "{schema}".speech_artifacts FROM "{role}"',
        "INSERT columns do not match the declared surface on speech_artifacts",
    ),
    (
        "column-writable-column-references",
        'GRANT REFERENCES (artifact_id) ON "{schema}".speech_artifacts TO "{role}"',
        "must not hold column REFERENCES on speech_artifacts",
    ),
    (
        "read-only-column-insert",
        'GRANT INSERT (workspace_id) ON "{schema}".speech_workspaces TO "{role}"',
        "must not hold column INSERT on speech_workspaces",
    ),
    (
        "read-only-column-update",
        'GRANT UPDATE (display_name) ON "{schema}".speech_workspaces TO "{role}"',
        "UPDATE columns do not match the declared surface on speech_workspaces",
    ),
    (
        "read-only-column-references",
        'GRANT REFERENCES (workspace_id) ON "{schema}".speech_workspaces TO "{role}"',
        "must not hold column REFERENCES on speech_workspaces",
    ),
    (
        "read-only-table-references",
        'GRANT REFERENCES ON "{schema}".speech_workspaces TO "{role}"',
        "must not hold REFERENCES on speech_workspaces",
    ),
    (
        "declared-extra-table-delete",
        'GRANT DELETE ON "{schema}".coordination_jobs TO "{role}"',
        "must not hold DELETE on coordination_jobs",
    ),
    (
        "writable-table-update",
        'GRANT UPDATE ON "{schema}".speech_jobs TO "{role}"',
        "UPDATE columns do not match the declared surface on speech_jobs",
    ),
    (
        "writable-extra-column-update",
        'GRANT UPDATE (status) ON "{schema}".speech_voice_drafts TO "{role}"',
        "UPDATE columns do not match the declared surface on speech_voice_drafts",
    ),
    (
        "append-only-table-update",
        'GRANT UPDATE ON "{schema}".speech_job_events TO "{role}"',
        "UPDATE columns do not match the declared surface on speech_job_events",
    ),
    (
        "undeclared-table",
        'GRANT SELECT ON "{schema}".speech_pronunciation_families TO "{role}"',
        "undeclared table speech_pronunciation_families",
    ),
    (
        # 绑定互斥的行锁许可:缺 INSERT 拿不到桶行,缺 UPDATE 拿不到行锁,缺 SELECT 读不回
        # 锁住的那一行。三列都是启动条件,不是第一次请求时才失败。
        "keyed-lock-missing-insert",
        'REVOKE INSERT (bucket_no) ON "{schema}".coordination_keyed_locks FROM "{role}"',
        "INSERT columns do not match the declared surface on coordination_keyed_locks",
    ),
    (
        "keyed-lock-missing-row-lock-update",
        'REVOKE UPDATE (version) ON "{schema}".coordination_keyed_locks FROM "{role}"',
        "lacks UPDATE on coordination_keyed_locks.version",
    ),
    (
        "keyed-lock-missing-select",
        'REVOKE SELECT (bucket_no) ON "{schema}".coordination_keyed_locks FROM "{role}"',
        "missing SELECT on coordination_keyed_locks.bucket_no",
    ),
    (
        "schema-create",
        'GRANT CREATE ON SCHEMA "{schema}" TO "{role}"',
        "must not hold CREATE on schema",
    ),
    (
        "missing-schema-usage",
        'REVOKE USAGE ON SCHEMA "{schema}" FROM "{role}"',
        "lacks USAGE on schema",
    ),
)


@pytest.mark.parametrize(
    ("grant", "detail"),
    [(grant, detail) for _, grant, detail in JOB_MISGRANTS],
    ids=[case for case, _, _ in JOB_MISGRANTS],
)
def test_job_writer_startup_rejects_each_single_misgrant(
    jobs_db: JobSandbox, grant: str, detail: str
) -> None:
    jobs_db.admin.execute(grant.format(schema=jobs_db.schema, role=jobs_db.role))
    with _connect(jobs_db, jobs_db.role) as connection, pytest.raises(ValueError, match=detail):
        _verify_privileges(connection, jobs_db.schema)
    runtime = JobRuntime(_job_settings(jobs_db))
    with pytest.raises(ValueError, match="Public Job writer startup rejected"):
        runtime.open()
    assert runtime.jobs is None


def _apply_job_writer_grants(jobs_db: JobSandbox, role: str) -> None:
    for statement in (
        *job_runtime_grants(jobs_db.schema, role),
        *job_dispatch_grants(jobs_db.schema, role),
        *public_job_grants(jobs_db.schema, role),
        *voice_draft_grants(jobs_db.schema, role),
        *public_job_submission_grants(jobs_db.schema, role),
        *job_cancellation_fence_grants(jobs_db.schema, role),
        *cancellation_not_submitted_grants(jobs_db.schema, role),
        *cancellation_reconciliation_grants(jobs_db.schema, role),
        *artifact_publisher_grants(jobs_db.schema, role),
        *deletion_plan_grants(jobs_db.schema, role),
    ):
        jobs_db.admin.execute(statement)


def _apply_job_writer_baseline(jobs_db: JobSandbox, role: str) -> None:
    """Grant functions plus the read/UPDATE projection already provisioned for the
    combined writer; the README migration only replaces the INSERT surface."""
    _apply_job_writer_grants(jobs_db, role)
    for statement in (
        f'GRANT SELECT ON "{jobs_db.schema}".admission_operations, '
        f'"{jobs_db.schema}".coordination_jobs TO "{role}"',
        f"GRANT UPDATE (claim_owner_id, claim_expires_at, claim_version, job_state) "
        f'ON "{jobs_db.schema}".coordination_jobs TO "{role}"',
        f'GRANT SELECT ON "{jobs_db.schema}".speech_workspaces, '
        f'"{jobs_db.schema}".speech_publications, '
        f'"{jobs_db.schema}".speech_publication_heads, '
        f'"{jobs_db.schema}".speech_catalog_state, '
        f'"{jobs_db.schema}".speech_publication_retirements, '
        f'"{jobs_db.schema}".speech_binding_revisions, '
        f'"{jobs_db.schema}".speech_assets, '
        f'"{jobs_db.schema}".speech_pronunciation_revisions TO "{role}"',
    ):
        jobs_db.admin.execute(statement)


def test_documented_upgrade_migration_restores_the_job_writer(
    jobs_db: JobSandbox,
) -> None:
    role = _create_role(jobs_db, "job_upgrade")
    tables = tuple(JOB_WRITER_INSERT_COLUMNS)
    try:
        _apply_job_writer_baseline(jobs_db, role)
        # Rebuild the pre-upgrade shape: table-level INSERT, no column grants.
        for table in tables:
            rows = jobs_db.query(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s ORDER BY ordinal_position",
                (jobs_db.schema, table),
            )
            columns = ", ".join(f'"{row["column_name"]}"' for row in rows)
            jobs_db.admin.execute(f'REVOKE INSERT ON "{jobs_db.schema}".{table} FROM "{role}"')
            jobs_db.admin.execute(
                f'REVOKE INSERT ({columns}) ON "{jobs_db.schema}".{table} FROM "{role}"'
            )
            jobs_db.admin.execute(f'GRANT INSERT ON "{jobs_db.schema}".{table} TO "{role}"')
        with _connect(jobs_db, role) as connection, pytest.raises(ValueError) as caught:
            _verify_privileges(connection, jobs_db.schema)
        assert "must not hold INSERT on" in str(caught.value)
        assert "re-grant INSERT only on the declared columns" in str(caught.value)

        # The exact steps documented in deploy/README.md: revoke the table grants,
        # then re-apply the Job-writer grant functions (never the admission role).
        for table in tables:
            jobs_db.admin.execute(f'REVOKE INSERT ON "{jobs_db.schema}".{table} FROM "{role}"')
        _apply_job_writer_grants(jobs_db, role)
        with _connect(jobs_db, role) as connection:
            _verify_privileges(connection, jobs_db.schema)
    finally:
        _drop_role(jobs_db, role)


def test_job_writer_table_insert_message_names_the_regrant(
    jobs_db: JobSandbox,
) -> None:
    role = _create_role(jobs_db, "job_msg")
    try:
        _apply_job_writer_baseline(jobs_db, role)
        jobs_db.admin.execute(f'GRANT INSERT ON "{jobs_db.schema}".coordination_jobs TO "{role}"')
        with _connect(jobs_db, role) as connection, pytest.raises(ValueError) as caught:
            _verify_privileges(connection, jobs_db.schema)
        assert str(caught.value) == (
            "Public Job writer must not hold INSERT on coordination_jobs; "
            "revoke the table-level grant, then re-grant INSERT only on the declared "
            "columns; see deploy/README.md upgrade section"
        )
    finally:
        _drop_role(jobs_db, role)


def test_job_writer_writes_and_cancels_a_real_chain(jobs_db: JobSandbox) -> None:
    """Writer-surface creation/cancel chain; JobDispatcher claim/submit is covered by
    ``test_job_dispatch_pg.py`` and is not driven here."""
    runtime = JobRuntime(_job_settings(jobs_db))
    runtime.open()
    try:
        assert runtime.jobs is not None
    finally:
        runtime.close()
    app = create_app(settings=_job_settings(jobs_db), jobs=jobs_db.jobs)

    async def run() -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            created = await client.post(
                "/v1/nexus/jobs", json=_body(), headers={"Idempotency-Key": "synthetic-561-chain-1"}
            )
            assert created.status_code == 202, created.text
            job_id = created.json()["id"]
            for table in (
                "coordination_jobs",
                "coordination_outbox",
                "speech_jobs",
                "speech_job_events",
                "speech_job_submissions",
                "speech_job_intents",
                "admission_operations",
            ):
                assert jobs_db.count(table) == 1, table
            jobs_db.jobs.advance(job_id, "running")
            succeeded = jobs_db.jobs.advance(
                job_id,
                "succeeded",
                result_json=(
                    '{"kind":"tts","audio_artifact_id":"artifact-synthetic",'
                    '"receipt_id":"receipt-synthetic"}'
                ),
            )
            assert succeeded.state == "succeeded"

            running = await client.post(
                "/v1/nexus/jobs", json=_body(), headers={"Idempotency-Key": "synthetic-561-chain-2"}
            )
            assert running.status_code == 202, running.text
            running_id = running.json()["id"]
            jobs_db.jobs.advance(running_id, "running")
            view = jobs_db.jobs.cancel(
                running_id, request_id="synthetic-cancel-2", idempotency_key=None
            )
            assert view.job.state == "cancelling"
            settled = jobs_db.jobs.settle_cancelled(
                running_id, expected_version=view.job.status_version
            )
            assert settled.state == "cancelled"

            pending = await client.post(
                "/v1/nexus/jobs", json=_body(), headers={"Idempotency-Key": "synthetic-561-chain-3"}
            )
            assert pending.status_code == 202, pending.text
            pending_id = pending.json()["id"]
            direct = jobs_db.jobs.cancel(
                pending_id, request_id="synthetic-cancel-3", idempotency_key=None
            )
            assert direct.job.state == "cancelled"

    asyncio.run(run())


def test_job_writer_rejects_extra_artifact_insert_column(jobs_db: JobSandbox) -> None:
    jobs_db.admin.execute(
        f'ALTER TABLE "{jobs_db.schema}".speech_artifacts ADD COLUMN extra_probe TEXT'
    )
    jobs_db.admin.execute(
        f'GRANT INSERT (extra_probe) ON "{jobs_db.schema}".speech_artifacts TO "{jobs_db.role}"'
    )
    with (
        _connect(jobs_db, jobs_db.role) as connection,
        pytest.raises(
            ValueError, match="INSERT columns do not match the declared surface on speech_artifacts"
        ),
    ):
        _verify_privileges(connection, jobs_db.schema)


def test_job_writer_without_the_draft_publication_view_fails_startup(
    jobs_db: JobSandbox,
) -> None:
    """A published draft is unreadable without the projection, so startup refuses.

    The view is the only place the draft reader can learn the published voice and
    the validation Job; without the grant ``getVoiceDraft`` cannot answer its
    declared 200 for a published draft (#519).
    """
    jobs_db.admin.execute(
        f'REVOKE SELECT ON "{jobs_db.schema}".speech_voice_draft_publications FROM "{jobs_db.role}"'
    )
    with (
        _connect(jobs_db, jobs_db.role) as connection,
        pytest.raises(ValueError, match="lacks SELECT on speech_voice_draft_publications"),
    ):
        _verify_privileges(connection, jobs_db.schema)
    runtime = JobRuntime(_job_settings(jobs_db))
    with pytest.raises(ValueError, match="Public Job writer startup rejected"):
        runtime.open()
    assert runtime.jobs is None


def test_job_writer_minimum_role_starts_and_creates_one_job(jobs_db: JobSandbox) -> None:
    runtime = JobRuntime(_job_settings(jobs_db))
    runtime.open()
    try:
        assert runtime.jobs is not None
    finally:
        runtime.close()
    headers = {"Idempotency-Key": "synthetic-561-job"}
    app = create_app(settings=_job_settings(jobs_db), jobs=jobs_db.jobs)

    async def create() -> Any:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/v1/nexus/jobs", json=_body(), headers=headers)

    created = asyncio.run(create())
    assert created.status_code == 202, created.text
    assert created.json()["status"] == "queued"


BINDING_WRITER_MISGRANTS = (
    (
        "table-references",
        'GRANT REFERENCES ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold REFERENCES on speech_binding_revisions",
    ),
    (
        "table-trigger",
        'GRANT TRIGGER ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold TRIGGER on speech_binding_revisions",
    ),
    (
        "column-references",
        'GRANT REFERENCES (revision) ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold column REFERENCES on speech_binding_revisions",
    ),
)


@pytest.mark.parametrize(
    ("grant", "detail"),
    [(grant, detail) for _, grant, detail in BINDING_WRITER_MISGRANTS],
    ids=[case for case, _, _ in BINDING_WRITER_MISGRANTS],
)
def test_binding_writer_startup_rejects_each_single_misgrant(
    jobs_db: JobSandbox, grant: str, detail: str
) -> None:
    role = _create_role(jobs_db, "bind_bad")
    try:
        for statement in binding_draft_grants(jobs_db.schema, role):
            jobs_db.admin.execute(statement)
        jobs_db.admin.execute(grant.format(schema=jobs_db.schema, role=role))
        runtime = BindingRuntime(_binding_settings(jobs_db, writer=role, reader=None))
        with pytest.raises(ValueError, match=detail), _connect(jobs_db, role) as connection:
            runtime._verify_role(connection, role)
        with pytest.raises(ValueError, match="Binding writer startup rejected"):
            runtime.open()
    finally:
        _drop_role(jobs_db, role)


BINDING_ADMIN_MISGRANTS = (
    (
        "table-insert",
        'GRANT INSERT ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold INSERT on speech_binding_revisions",
    ),
    (
        "table-trigger",
        'GRANT TRIGGER ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold TRIGGER on speech_binding_revisions",
    ),
    (
        "column-insert",
        'GRANT INSERT (revision) ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold column INSERT on speech_binding_revisions",
    ),
    (
        "column-update",
        'GRANT UPDATE (revision) ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold column UPDATE on speech_binding_revisions",
    ),
    (
        "column-references",
        'GRANT REFERENCES (revision) ON "{schema}".speech_binding_revisions TO "{role}"',
        "must not hold column REFERENCES on speech_binding_revisions",
    ),
    (
        "undeclared-table",
        'GRANT SELECT ON "{schema}".speech_jobs TO "{role}"',
        "undeclared table speech_jobs",
    ),
)


@pytest.mark.parametrize(
    ("grant", "detail"),
    [(grant, detail) for _, grant, detail in BINDING_ADMIN_MISGRANTS],
    ids=[case for case, _, _ in BINDING_ADMIN_MISGRANTS],
)
def test_binding_admin_reader_startup_rejects_each_single_misgrant(
    jobs_db: JobSandbox, grant: str, detail: str
) -> None:
    role = _create_role(jobs_db, "bind_admin_bad")
    try:
        for statement in binding_admin_reader_grants(jobs_db.schema, role):
            jobs_db.admin.execute(statement)
        jobs_db.admin.execute(grant.format(schema=jobs_db.schema, role=role))
        runtime = BindingAdminReaderRuntime(_binding_settings(jobs_db, writer=None, reader=role))
        with _connect(jobs_db, role) as connection, pytest.raises(ValueError, match=detail):
            runtime._verify_role(connection, role)
        with pytest.raises(ValueError, match="Binding admin reader startup rejected"):
            runtime.open()
    finally:
        _drop_role(jobs_db, role)


def test_binding_minimum_roles_create_and_read_one_draft(jobs_db: JobSandbox) -> None:
    writer = _create_role(jobs_db, "bind_ok")
    reader = _create_role(jobs_db, "bind_admin_ok")
    try:
        for statement in binding_draft_grants(jobs_db.schema, writer):
            jobs_db.admin.execute(statement)
        for statement in binding_admin_reader_grants(jobs_db.schema, reader):
            jobs_db.admin.execute(statement)
        settings = _binding_settings(jobs_db, writer=writer, reader=reader)
        app = create_app(settings=settings)
        body = binding_request()
        with TestClient(app) as client:
            created = client.post(
                CREATE_PATH, json=body, headers={"Idempotency-Key": "synthetic-561-binding"}
            )
            assert created.status_code == 201, created.text
            revision = created.json()["revision"]
            fixed = f"{CREATE_PATH}/{body['binding_id']}/revisions/{revision}"
            read = client.get(fixed)
            assert read.status_code == 200, read.text
            assert read.json()["binding_id"] == body["binding_id"]
            assert app.state.binding_runtime.provider is not None
            assert app.state.binding_admin_runtime.provider is not None
    finally:
        _drop_role(jobs_db, reader)
        _drop_role(jobs_db, writer)


@dataclass
class WorkbenchSandbox:
    url: str
    schema: str
    role: str
    admin: Any
    # The sandbox this workbench runs beside; its schema also carries the migrated
    # product tables, which are outside the workbench schema by construction.
    jobs_schema: str

    def settings(self, *, cleanup_role: str | None = None) -> WorkbenchSettings:
        cleanup = self.role if cleanup_role is None else cleanup_role
        return WorkbenchSettings(
            database_url=SecretStr(make_conninfo(self.url, user=self.role, password=ROLE_PASSWORD)),
            cleanup_database_url=SecretStr(
                make_conninfo(self.url, user=cleanup, password=ROLE_PASSWORD)
            ),
            database_schema=self.schema,
            workspace_id="workspace-runtime",
            deployment_id="synthetic-561",
            cursor_key="synthetic-32-byte-cursor-key-test-only",
        )


@pytest.fixture
def workbench_db(jobs_db: JobSandbox) -> Iterator[WorkbenchSandbox]:
    schema = "wb561_" + uuid.uuid4().hex[:10]
    role = _create_role(jobs_db, "wb")
    try:
        jobs_db.admin.execute(bootstrap_sql(schema))
        jobs_db.admin.execute(runtime_grants_sql(schema, role))
        yield WorkbenchSandbox(
            url=jobs_db.url,
            schema=schema,
            role=role,
            admin=jobs_db.admin,
            jobs_schema=jobs_db.schema,
        )
    finally:
        jobs_db.admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        _drop_role(jobs_db, role)


WORKBENCH_MISGRANTS = (
    (
        "table-references",
        'GRANT REFERENCES ON "{schema}".projects TO "{role}"',
        "runtime role must not hold REFERENCES on projects",
    ),
    (
        "table-trigger",
        'GRANT TRIGGER ON "{schema}".projects TO "{role}"',
        "runtime role must not hold TRIGGER on projects",
    ),
    (
        "read-only-table-insert",
        'GRANT INSERT ON "{schema}".deletion_ledger TO "{role}"',
        "runtime role must not hold INSERT on deletion_ledger",
    ),
    (
        "read-only-column-insert",
        'GRANT INSERT (completed_at) ON "{schema}".deletion_ledger TO "{role}"',
        "runtime role must not hold column INSERT on deletion_ledger",
    ),
    (
        "read-only-column-update",
        'GRANT UPDATE (completed_at) ON "{schema}".deletion_ledger TO "{role}"',
        "runtime role must not hold column UPDATE on deletion_ledger",
    ),
    (
        "column-references",
        'GRANT REFERENCES (id) ON "{schema}".projects TO "{role}"',
        "runtime role must not hold column REFERENCES on projects",
    ),
)


@pytest.mark.parametrize(
    ("grant", "detail"),
    [(grant, detail) for _, grant, detail in WORKBENCH_MISGRANTS],
    ids=[case for case, _, _ in WORKBENCH_MISGRANTS],
)
async def test_workbench_startup_rejects_each_single_misgrant(
    workbench_db: WorkbenchSandbox, grant: str, detail: str
) -> None:
    workbench_db.admin.execute(grant.format(schema=workbench_db.schema, role=workbench_db.role))
    with pytest.raises(RuntimeStartupError) as caught:
        await check_database(workbench_db.settings())
    message = str(caught.value)
    assert message.startswith("Workbench runtime database is unavailable or unsafe.")
    if detail:
        assert detail in message
    assert workbench_db.schema not in message


def _foreign_relation(db: WorkbenchSandbox) -> tuple[str, str]:
    """Name the migrated product table this sandbox uses as its foreign surface.

    ``jobs_db`` ran the migration, so the product tables exist in this sandbox's own
    schema, which is outside the workbench schema the startup check inspects. That is
    the surface a shared `sn_api` identity holds privileges on, so naming it keeps
    the case about the *identity* rather than about one discovered relation.

    Both parts are named instead of discovered. Discovering by catalog order returns
    another worker's ``sn_jobs_*`` sandbox table, and two sessions updating one
    ``pg_class.relacl`` row — this test's ``GRANT`` against that worker's sandbox
    ``GRANT``/``DROP OWNED BY`` — raise ``tuple concurrently updated``. A sandbox
    schema is the only writer of its own catalog rows, so this stays deterministic.
    """
    schema, relation = db.jobs_schema, "admission_attempts"
    present = db.admin.execute(
        "SELECT pg_catalog.to_regclass(%s) IS NOT NULL AS present",
        (f"{schema}.{relation}",),
    ).fetchone()
    assert present is not None and present["present"], (
        f"the migration left no product table {schema}.{relation} to stand outside "
        "the workbench schema"
    )
    return schema, relation


def test_foreign_relation_is_the_migrated_product_table(
    workbench_db: WorkbenchSandbox,
) -> None:
    """The foreign surface is a named product table, not whichever relation sorts first.

    Both refusal cases below pass for *any* out-of-schema grant, so they cannot tell
    a real product table from another worker's sandbox table. Pinning schema and table
    name is what goes red if the helper starts discovering relations again.
    """
    schema, relation = _foreign_relation(workbench_db)
    assert schema == workbench_db.jobs_schema
    assert schema != workbench_db.schema
    assert relation == "admission_attempts"


async def test_workbench_startup_refuses_an_identity_with_foreign_privileges(
    workbench_db: WorkbenchSandbox,
) -> None:
    """The exact surface plus one outside grant is a shared identity, so it fails.

    `check_database` inspects the configured workbench schema only, which cannot
    see a role that also holds authority over the speech product tables. Pointing
    `SPEECHNEXUS_WORKBENCH_DATABASE_URL` at the API's `sn_api` identity is that
    shape: the workbench surface would pass while the identity stays broad. The
    startup check must refuse the wider identity instead of serving with it.
    """
    relation = ".".join(_foreign_relation(workbench_db))
    workbench_db.admin.execute(f'GRANT SELECT ON {relation} TO "{workbench_db.role}"')
    with pytest.raises(RuntimeStartupError) as caught:
        await check_database(workbench_db.settings())
    message = str(caught.value)
    assert message.startswith("Workbench runtime database is unavailable or unsafe.")
    assert relation in message
    assert "revoke the foreign grant" in message
    assert workbench_db.schema not in message


@pytest.mark.parametrize(
    ("grant", "inherits_any_privilege"),
    (
        ('GRANT "{wider}" TO "{role}"', True),
        ('GRANT "{wider}" TO "{role}" WITH INHERIT FALSE, SET TRUE', False),
    ),
    ids=("inherit", "no-inherit"),
)
async def test_workbench_startup_refuses_a_role_reachable_into_another_schema(
    workbench_db: WorkbenchSandbox,
    grant: str,
    inherits_any_privilege: bool,
) -> None:
    """`SET ROLE` is the authority a request reaches, so the scan follows it.

    The `no-inherit` arm is the case that used to pass: with `WITH INHERIT FALSE`
    the login inherits nothing, so every `has_*_privilege` predicate over the
    foreign relation answers false and the declared surface stays exact — yet
    `SET ROLE {wider}` still turns the session into that role. The scan therefore
    judges the login *and* the roles it can switch to, and names the role the
    foreign grant is actually held by.
    """
    relation = ".".join(_foreign_relation(workbench_db))
    wider = _create_role(workbench_db, "wbwider")
    try:
        workbench_db.admin.execute(f'GRANT SELECT ON {relation} TO "{wider}"')
        workbench_db.admin.execute(grant.format(wider=wider, role=workbench_db.role))
        inherited = workbench_db.admin.execute(
            "SELECT pg_catalog.has_table_privilege(%s, %s, 'SELECT') AS inherited",
            (workbench_db.role, relation),
        ).fetchone()
        assert inherited["inherited"] is inherits_any_privilege
        with pytest.raises(RuntimeStartupError) as caught:
            await check_database(workbench_db.settings())
        message = str(caught.value)
        assert f"must not hold privileges on {relation}" in message
        assert "revoke the foreign grant" in message
        # An inherited grant is already the login's own authority, so only the
        # invisible arm has to say which role the reach comes through.
        assert (f"reachable through role {wider}" in message) is not inherits_any_privilege
    finally:
        workbench_db.admin.execute(f'REVOKE "{wider}" FROM "{workbench_db.role}"')
        _drop_role(workbench_db, wider)


async def test_workbench_cleanup_identity_refuses_foreign_privileges(
    workbench_db: WorkbenchSandbox,
) -> None:
    """The erasing identity is held to the same boundary as the serving one.

    A cleanup DSN pointed at the API's wide identity passes every check that only
    looks at the workbench schema, yet it would erase with the API's whole
    authority. `check_cleanup_identity` must refuse it and name the relation
    outside the workbench schema that it can still reach.
    """
    relation = ".".join(_foreign_relation(workbench_db))
    workbench_db.admin.execute(f'GRANT SELECT ON {relation} TO "{workbench_db.role}"')
    with pytest.raises(RuntimeStartupError) as caught:
        await check_cleanup_identity(workbench_db.settings())
    message = str(caught.value)
    assert "cleanup role must not hold privileges on" in message
    assert relation in message
    assert "revoke the foreign grant" in message
    assert workbench_db.schema not in message


async def test_workbench_cleanup_identity_refuses_a_role_reachable_into_another_schema(
    workbench_db: WorkbenchSandbox,
) -> None:
    """A reachable wide role on the erasing identity is the same bypass as on the serving one."""
    relation = ".".join(_foreign_relation(workbench_db))
    wider = _create_role(workbench_db, "wbwider")
    try:
        workbench_db.admin.execute(f'GRANT SELECT ON {relation} TO "{wider}"')
        workbench_db.admin.execute(
            f'GRANT "{wider}" TO "{workbench_db.role}" WITH INHERIT FALSE, SET TRUE'
        )
        with pytest.raises(RuntimeStartupError) as caught:
            await check_cleanup_identity(workbench_db.settings())
        message = str(caught.value)
        assert "cleanup role must not hold privileges on" in message
        assert relation in message
        assert f"reachable through role {wider}" in message
    finally:
        workbench_db.admin.execute(f'REVOKE "{wider}" FROM "{workbench_db.role}"')
        _drop_role(workbench_db, wider)


async def test_workbench_startup_accepts_a_group_role_confined_to_the_workbench_schema(
    workbench_db: WorkbenchSandbox,
) -> None:
    """Refusing every membership would forbid a normal group-role deployment.

    A login that belongs to a group holding only workbench grants can `SET ROLE` to
    it and reach nothing new, so the scan must pass: the boundary is the reachable
    authority, not the existence of a membership. `tests/integration/test_workbench_re-
    covery_postgres.py` and `tests/integration/test_workbench_runtime.py` cover the
    same shape through a DSN `role=` switch on the cleanup and runtime identities.
    """
    group = _create_role(workbench_db, "wbgroup")
    try:
        workbench_db.admin.execute(
            f'GRANT SELECT ON ALL TABLES IN SCHEMA "{workbench_db.schema}" TO "{group}"'
        )
        workbench_db.admin.execute(
            f'GRANT "{group}" TO "{workbench_db.role}" WITH INHERIT FALSE, SET TRUE'
        )
        await check_database(workbench_db.settings())
    finally:
        workbench_db.admin.execute(f'REVOKE "{group}" FROM "{workbench_db.role}"')
        _drop_role(workbench_db, group)


async def test_workbench_minimum_role_starts_and_creates_one_project(
    workbench_db: WorkbenchSandbox,
) -> None:
    settings = workbench_db.settings()
    await check_database(settings)
    async with await psycopg.AsyncConnection.connect(
        settings.database_url.get_secret_value(), autocommit=False
    ) as connection:
        async with connection.transaction():
            await connection.execute(
                f'INSERT INTO "{workbench_db.schema}".projects '
                "(id, workspace_id, created_at, metadata_revision) "
                "VALUES ('project-561', 'workspace-runtime', now(), 1)"
            )
            await connection.execute(
                f'INSERT INTO "{workbench_db.schema}".project_versions '
                "(project_id, revision, name, description, status, updated_at) "
                "VALUES ('project-561', 1, 'synthetic project', NULL, 'active', now())"
            )
        row = await (
            await connection.execute(
                f'SELECT name FROM "{workbench_db.schema}".project_versions '
                "WHERE project_id='project-561'"
            )
        ).fetchone()
    assert row == ("synthetic project",)
