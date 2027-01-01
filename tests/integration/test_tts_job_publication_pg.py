"""Public TTS Jobs against production dispatch, PostgreSQL and versioned MinIO."""

from __future__ import annotations

import hashlib
import io
import os
import uuid
import wave
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx
import pytest
from minio import Minio
from minio.commonconfig import ENABLED
from minio.versioningconfig import VersioningConfig
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from speechnexus_contracts.execution import parse
from tests.fake.readiness import StaticProbe
from tests.integration.test_coordination_foundation import foundation as foundation
from tests.integration.test_job_dispatch_settlement_pg import (
    _capacity_snapshot,
    _Gateway,
    _lease,
)
from tests.integration.test_production_admission import AdmissionDatabase
from tests.integration.test_production_admission import admission_database as admission_database
from tests.integration.test_production_jobs import database as database
from tests.integration.test_production_runtime_intents import runtime_database as runtime_database
from tests.integration.test_public_job_admission_http_pg import PREFIX, _add_spare_host, _body
from tests.integration.test_public_job_atomic_admission_pg import WORKSPACE, _seed, _store
from tests.integration.test_result_publication_real_storage import (
    OBJECT_VARIABLES,
    ROLE_PASSWORD,
    _dispatch_settings,
    _reader_settings,
)
from tests.unit.gateway.test_tts_results_minio import prepared

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.job_dispatch_runtime import (
    JobDispatchRuntime,
    build_dispatch_dependencies,
)
from speechnexus_backend.speech.application.assets import AssetService
from speechnexus_backend.speech.application.public_jobs import PublicJobs
from speechnexus_backend.speech.application.readiness import ReadinessService
from speechnexus_backend.speech.domain.job_dispatch import (
    result_artifact_identity,
    result_object_key,
    submit_intent_identity,
)
from speechnexus_backend.speech.infrastructure.artifact_schema import artifact_reader_grants
from speechnexus_backend.speech.infrastructure.execution_gateway_adapter import (
    ExecutionGatewayAdapter,
)
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayExecutionClient,
)
from speechnexus_gateway.domain.execution_results import ExecutionAudioStagingResult
from speechnexus_gateway.infrastructure.tts_results_minio import MinioTtsResults

pytestmark = [
    pytest.mark.integration,
    pytest.mark.parametrize("database", ["postgresql"], indirect=True),
]


@contextmanager
def _versioned_bucket(client: Minio, purpose: str) -> Iterator[str]:
    bucket = f"sn-tts-{purpose}-{uuid.uuid4().hex}"
    client.make_bucket(bucket)
    try:
        client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
        yield bucket
    finally:
        for item in client.list_objects(bucket, recursive=True, include_version=True):
            client.remove_object(bucket, item.object_name, version_id=item.version_id)
        client.remove_bucket(bucket)


@pytest.mark.parametrize("corrupt_digest", [False, True], ids=["valid-wav", "digest-mismatch"])
async def test_public_tts_job_publishes_only_verified_wav(
    admission_database: AdmissionDatabase,
    corrupt_digest: bool,
) -> None:
    _seed(admission_database)
    foundation = admission_database.runtime.foundation
    db = foundation.database
    _add_spare_host(db)
    baseline = _capacity_snapshot(db)
    endpoint, access, secret = (os.environ.get(name) for name in OBJECT_VARIABLES)
    if not endpoint or not access or not secret:
        pytest.fail("Configure isolated MinIO with " + ", ".join(OBJECT_VARIABLES))
    assert endpoint.startswith("http://127.0.0.1:"), "Use the isolated local MinIO"
    objects = Minio(
        endpoint.removeprefix("http://"),
        access_key=access,
        secret_key=secret,
        secure=False,
        region="us-east-1",
    )
    reader = "tts_reader_" + uuid.uuid4().hex
    db.query(f"CREATE ROLE \"{reader}\" LOGIN PASSWORD '{ROLE_PASSWORD}'")
    with ExitStack() as cleanup:
        cleanup.callback(db.query, f'DROP ROLE "{reader}"')
        cleanup.callback(db.query, f'DROP OWNED BY "{reader}"')
        for grant in artifact_reader_grants(db.schema, reader):
            db.query(grant)
        artifacts = cleanup.enter_context(_versioned_bucket(objects, "published"))
        staging = cleanup.enter_context(_versioned_bucket(objects, "staging"))
        worker_url = make_conninfo(
            db.url, user=foundation.speech_role, password="synthetic_foundation_test"
        )
        settings = _dispatch_settings(
            worker_url, db.schema, endpoint, artifacts, staging, access, secret
        ).model_copy(update={"dispatch_kinds": "tts"})
        reader_settings = _reader_settings(
            db.url, db.schema, reader, endpoint, artifacts, access, secret
        ).model_copy(
            update={
                "capability_default_workspace_id": WORKSPACE,
                "job_writer_database_url": SecretStr(worker_url),
            }
        )
        store = _store(admission_database)
        app = create_app(
            settings=reader_settings,
            assets=cast(AssetService, object()),
            readiness=ReadinessService([StaticProbe("fixture")], timeout_seconds=1),
            jobs=PublicJobs(store, store),
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api,
        ):
            request = _body(output={"audio_format": "wav", "save_artifacts": True})
            headers = {"Idempotency-Key": "synthetic-public-tts-wav"}
            created = await api.post(PREFIX, json=request, headers=headers)
            assert created.status_code == 202, created.text
            job_id = created.json()["id"]
            job_url = f"{PREFIX}/{job_id}"
            assert created.headers["Location"] == job_url
            admitted_lease = _lease(db, job_id)
            assert admitted_lease["lease_state"] == "reserved"
            held = _capacity_snapshot(db)
            assert held["quota"]["held_attempts"] == baseline["quota"]["held_attempts"] + 1

            submit_id = submit_intent_identity(job_id)
            gateway = _Gateway(db)
            audio_store = MinioTtsResults(
                endpoint=endpoint,
                bucket=staging,
                access_key=access,
                secret_key=secret,
                timeout_seconds=3,
            )
            audio = prepared()
            staged: ExecutionAudioStagingResult | None = None
            staging_reads = 0
            send_bad_digest = corrupt_digest

            async def gateway_http(request: httpx.Request) -> httpx.Response:
                nonlocal staged, staging_reads
                if request.url.path != f"/internal/v1/executions/{submit_id}/audio-staging-result":
                    return gateway.handler(request)
                assert request.method == "GET"
                assert gateway.last_submission is not None
                assert gateway.last_submission["submit_intent_id"] == submit_id
                assert gateway.last_submission["lease_id"] == admitted_lease["lease_id"]
                command = gateway.last_submission["command"]
                assert command["kind"] == "tts" and command["task_kind"] == "tts_file"
                assert command["parameters"]["response_format"] == "wav"
                staging_reads += 1
                rows = db.query(
                    "SELECT request_digest FROM submit_intents WHERE submit_intent_id = %s",
                    (submit_id,),
                )
                assert len(rows) == 1
                digest = rows[0]["request_digest"]
                if staged is None:
                    result = replace(audio, workspace_id=WORKSPACE, request_digest=digest)
                    staged = await audio_store.stage(result, cancelled=lambda: False)
                    if not corrupt_digest:
                        # Make a read of the latest version observably wrong.
                        replacement = objects.put_object(
                            staging,
                            staged.reference.object_key,
                            io.BytesIO(b"\x00" * len(audio.body)),
                            len(audio.body),
                            content_type="audio/wav",
                        )
                        assert replacement.version_id != staged.storage_version
                receipt = staged.value()
                if send_bad_digest:
                    receipt["reference"]["content_sha256"] = "sha256:" + "0" * 64
                wire = parse(
                    "ExecutionAudioStagingResultResponse",
                    {
                        "submit_intent_id": submit_id,
                        "request_digest": digest,
                        "staging_result": receipt,
                    },
                )
                return httpx.Response(200, json=wire)

            artifact_id = result_artifact_identity(job_id, "tts")
            artifact_url = f"/v1/nexus/artifacts/{artifact_id}"
            object_key = result_object_key(WORKSPACE, artifact_id)
            async with ExecutionGatewayAdapter(
                GatewayExecutionClient(
                    base_url=str(settings.gateway_base_url),
                    credential=settings.gateway_credential,
                    timeout_seconds=settings.gateway_timeout_seconds,
                    max_retries=0,
                    backoff_seconds=0,
                    _transport=httpx.MockTransport(gateway_http),
                )
            ) as adapter:
                runtime = JobDispatchRuntime(
                    settings, build_dispatch_dependencies(settings), gateway=adapter
                )
                await runtime.open()
                try:
                    assert runtime.dispatcher is not None
                    batch = await runtime.dispatcher.run_once(settings.instance_id)
                    assert gateway.submit_calls == staging_reads == batch.claimed == 1
                    if corrupt_digest:
                        assert batch.unknown == 1 and batch.succeeded == 0
                        pending = await api.get(job_url)
                        assert pending.status_code == 200 and pending.json()["status"] == "running"
                        for path in (artifact_url, artifact_url + "/content"):
                            missing = await api.get(path)
                            assert missing.status_code == 404, missing.text
                            assert missing.json()["error"]["code"] == "artifact_not_published"
                        assert not list(objects.list_objects(artifacts, recursive=True))
                        assert _lease(db, job_id)["lease_state"] == "reserved"
                        assert _capacity_snapshot(db) == held

                        # Expire only the worker claim. The new owner must read the
                        # original execution and corrected receipt for the same version.
                        db.query(
                            "UPDATE coordination_jobs SET claim_expires_at = %s WHERE job_id = %s",
                            (datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1), job_id),
                        )
                        send_bad_digest = False
                        batch = await runtime.dispatcher.run_once("worker-result-recovery")
                        assert batch.claimed == batch.lease_reclaimed == 1
                        assert gateway.submit_calls == 1 and staging_reads == 2
                finally:
                    await runtime.close()

            assert batch.succeeded == 1 and batch.unknown == 0
            job = await api.get(job_url)
            assert job.status_code == 200
            assert job.json()["id"] == job_id
            assert job.json()["status"] == "succeeded"
            assert job.json()["result"]["audio_artifact_id"] == artifact_id
            metadata = await api.get(artifact_url)
            content = await api.get(artifact_url + "/content")
            versions = list(
                objects.list_objects(
                    artifacts,
                    prefix=object_key,
                    recursive=True,
                    include_version=True,
                )
            )
            assert metadata.status_code == 200, metadata.text
            assert content.status_code == 200
            assert metadata.json()["kind"] == "audio"
            assert metadata.json()["media_type"] == "audio/wav"
            assert metadata.json()["bytes"] == len(audio.body)
            assert metadata.json()["sha256"] == "sha256:" + hashlib.sha256(audio.body).hexdigest()
            assert metadata.json()["source_operation_id"] == job_id
            assert metadata.json()["receipt_id"] == job.json()["result"]["receipt_id"]
            assert content.content == audio.body
            with wave.open(io.BytesIO(content.content), "rb") as wav:
                assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 24000)
                assert wav.getnframes() == audio.audio.source_pcm_samples
            assert _lease(db, job_id)["lease_state"] == "released"
            assert _capacity_snapshot(db) == baseline
            assert len(versions) == 1 and versions[0].version_id
            assert db.query("SELECT storage_version_id FROM speech_artifacts") == [
                {"storage_version_id": versions[0].version_id}
            ]
            replay = await api.post(PREFIX, json=request, headers=headers)
            assert replay.status_code == 202, replay.text
            assert replay.json()["id"] == job_id
            assert replay.json()["result"]["audio_artifact_id"] == artifact_id
            assert db.query("SELECT job_id FROM speech_jobs") == [{"job_id": job_id}]
            assert db.query(
                "SELECT submit_intent_id FROM submit_intents WHERE operation_id = %s", (job_id,)
            ) == [{"submit_intent_id": submit_id}]
            assert _capacity_snapshot(db) == baseline
