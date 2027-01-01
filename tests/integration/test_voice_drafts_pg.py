"""Real migrated PG voice draft/Job atomicity; only caller-supplied isolated DSNs."""

import json
import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, cast

import psycopg
import pytest
from alembic import command
from httpx import ASGITransport, AsyncClient
from psycopg.rows import dict_row
from speechnexus_contracts import parse as parse_contract
from speechnexus_contracts.voice_drafts_http import validate_response
from tests.integration.test_public_job_progress_migration_pg import _isolated_schema
from tests.integration.test_public_jobs_http import JobSandbox, _seed_binding, _settings_for
from tests.integration.test_public_jobs_http import jobs_db as jobs_db
from tests.support.portable_pg import connect as portable_pg_connect
from tests.support.voice_recipe import plan_a_write_path  # noqa: F401
from tests.unit.backend.test_health import _settings

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.application.public_jobs import (
    JobOutcomeUnknownError,
    JobRejectedError,
    PublicJobs,
    VoiceDraftNotCandidateError,
    VoiceDraftNotGeneratableError,
    VoiceDraftStaleRevisionError,
    VoiceInputInvalidError,
)
from speechnexus_backend.speech.application.voice_drafts import (
    VoiceDraftNotFoundError,
    VoiceDrafts,
)
from speechnexus_backend.speech.domain.public_jobs import (
    JobCreateResult,
    JobState,
    NewPublicJob,
    PublicJobUnavailableError,
)
from speechnexus_backend.speech.infrastructure.job_dispatch_postgres import PostgresDispatchQueue
from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool
from speechnexus_backend.speech.infrastructure.public_jobs_postgres import PostgresPublicJobs
from speechnexus_backend.speech.infrastructure.voice_draft_schema import voice_draft_grants
from speechnexus_backend.speech.infrastructure.voice_drafts_postgres import PostgresVoiceDrafts

pytestmark = pytest.mark.integration


# Every business table this module's tests can write, so the function-level
# fixture can reset the shared module schema between cases. CASCADE covers the
# admission/coordination tables the Job path fills transitively.
_VOICE_RESET_TABLES = (
    "coordination_jobs",
    "coordination_outbox",
    "admission_operations",
    "admission_attempts",
    "speech_jobs",
    "speech_job_events",
    "speech_voice_drafts",
    "speech_voice_draft_revisions",
    "speech_voice_metadata_commands",
    "speech_assets",
    "speech_artifacts",
    "speech_binding_families",
    "speech_binding_commands",
    "speech_binding_revisions",
    "speech_publications",
    "speech_publication_heads",
    "speech_publication_retirements",
    "speech_catalog_state",
    # The consumer module (test_voice_publications_pg.py) reuses voice_db and
    # asserts against whole tables, so its own writes must reset too.
    "speech_voice_revisions",
    "speech_voice_publication_intents",
    "speech_voice_capability_evidence",
    "speech_asset_objects",
    "speech_asset_references",
    "speech_builtin_voice_approvals",
    "speech_builtin_voice_qualifications",
    "speech_builtin_voice_source_approvals",
)


def _seed_voice_bindings(admin: psycopg.Connection[dict[str, Any]]) -> None:
    """Publish the immutable voice-model/asr-model bindings and reference asset."""
    # New immutable publication rather than changing an existing binding.
    digest = "sha256:" + "b" * 64
    definition = json.dumps(
        {
            "logical_model": "voice-model",
            "tasks": ["voice_design", "voice_clone", "voice_validation"],
        }
    )
    admin.execute(
        "INSERT INTO speech_binding_families (binding_id,latest_revision) "
        "VALUES ('voice-model','1')"
    )
    admin.execute(
        "INSERT INTO speech_binding_commands "
        "(key_digest,binding_id,document_version,intent_json,request_digest) "
        "VALUES (%s,'voice-model',1,'{}',%s)",
        (digest, digest),
    )
    admin.execute(
        "INSERT INTO speech_binding_revisions "
        "(binding_id,revision,revision_id,key_digest,document_version,definition_json,"
        "definition_digest,request_digest,created_at_us) "
        "VALUES ('voice-model','1','voice-model-rev-1',%s,1,%s,%s,%s,1)",
        (digest, definition, digest, digest),
    )
    admin.execute(
        "INSERT INTO speech_publications (kind,object_id,revision,revision_id,published_at_us) "
        "VALUES ('binding','voice-model','1','voice-model-rev-1',1)"
    )
    admin.execute(
        "INSERT INTO speech_publication_heads "
        "(kind,object_id,revision,revision_id,updated_at_us) "
        "VALUES ('binding','voice-model','1','voice-model-rev-1',1)"
    )
    asr_digest = "sha256:" + "e" * 64
    admin.execute(
        "INSERT INTO speech_binding_families (binding_id,latest_revision) VALUES ('asr-model','1')"
    )
    admin.execute(
        "INSERT INTO speech_binding_commands "
        "(key_digest,binding_id,document_version,intent_json,request_digest) "
        "VALUES (%s,'asr-model',1,'{}',%s)",
        (asr_digest, asr_digest),
    )
    admin.execute(
        "INSERT INTO speech_binding_revisions "
        "(binding_id,revision,revision_id,key_digest,document_version,definition_json,"
        "definition_digest,request_digest,created_at_us) "
        "VALUES ('asr-model','1','asr-model-rev-1',%s,1,%s,%s,%s,1)",
        (
            asr_digest,
            json.dumps({"tasks": ["asr_file"]}),
            asr_digest,
            asr_digest,
        ),
    )
    admin.execute(
        "INSERT INTO speech_publications (kind,object_id,revision,revision_id,published_at_us) "
        "VALUES ('binding','asr-model','1','asr-model-rev-1',1)"
    )
    admin.execute(
        "INSERT INTO speech_publication_heads "
        "(kind,object_id,revision,revision_id,updated_at_us) "
        "VALUES ('binding','asr-model','1','asr-model-rev-1',1)"
    )
    admin.execute(
        "INSERT INTO speech_assets (asset_id,workspace_id,purpose,asset_state,upload_phase,"
        "bytes,sha256,request_digest,object_key,media_type,duration_ms,sample_rate_hz,channels,"
        "created_at_us,expires_at_us) VALUES ('synthetic-reference','workspace-default',"
        "'voice_reference','ready','settled',64,%s,%s,'synthetic-reference','audio/wav',"
        "10,16000,1,1,253402300799999999)",
        (digest, digest),
    )


@pytest.fixture(scope="module")
def voice_sandbox() -> Iterator[JobSandbox]:
    """One migrated schema and one pool for the whole module.

    The migration is the dominant per-case cost when it is function-scoped;
    instead every case resets the business tables through ``voice_db``, the
    same module-sandbox pattern test_quarantine_release.py already uses.
    """
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    # This helper creates a random schema inside try and always DROP CASCADEs
    # it in finally, even when migration or a later assertion fails.
    with _isolated_schema(url) as (config, admin):
        command.upgrade(config, "head")
        schema = str(config.attributes["schema"])
        with speech_pool(url, schema=schema, name="voice-drafts-test") as pool:
            adapter = PostgresPublicJobs(pool)
            yield JobSandbox(url, schema, "", admin, PublicJobs(adapter, adapter), pool)


@pytest.fixture
def voice_db(voice_sandbox: JobSandbox) -> Iterator[JobSandbox]:
    """Reset the shared module schema and reseed the binding fixtures."""
    db = voice_sandbox
    # These cases leak schema objects on purpose and would poison later cases
    # in a shared schema; the synthetic_* rejections are re-added per case.
    for table, constraint in (
        ("speech_voice_drafts", "synthetic_rejection"),
        ("speech_jobs", "synthetic_preview_rejection"),
        ("speech_voice_draft_revisions", "synthetic_revision_rejection"),
    ):
        db.query(
            f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint}",
        )
    db.query(
        "TRUNCATE TABLE " + ", ".join(_VOICE_RESET_TABLES) + " RESTART IDENTITY CASCADE",
    )
    # The migration seeds the singleton catalogue row from an empty publications
    # table, so the reset state is exactly revision 1; _seed_binding CASes on it.
    db.query(
        "INSERT INTO speech_catalog_state (singleton, revision, generated_at_us) "
        "VALUES (TRUE, 1, 0)",
    )
    _seed_binding(db.admin)
    _seed_voice_bindings(db.admin)
    yield db


def _provider(db: JobSandbox) -> VoiceDrafts:
    return VoiceDrafts(db.jobs, PostgresVoiceDrafts(db.pool))


def _body(kind: str) -> dict[str, Any]:
    return {
        "model": "voice-model",
        "input": (
            {"description": "Synthetic voice", "preview_text": "Synthetic preview"}
            if kind == "design"
            else {"reference_audio_asset_id": "synthetic-reference", "source_use_confirmed": True}
        ),
    }


@pytest.mark.parametrize("kind", ["design", "clone"])
async def test_create_replay_read_metadata_and_generation_lifecycle(
    voice_db: JobSandbox, kind: str
) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        path = "/v1/nexus/voice-" + ("designs" if kind == "design" else "clones")
        headers = {"Idempotency-Key": "voice-generation-key"}
        first = await http.post(path, json=_body(kind), headers=headers)
        assert first.status_code == 202, first.text
        body = first.json()
        draft_id, job_id = body["draft"]["id"], body["job"]["id"]
        assert body["draft"]["status"] == "generating"
        assert (await http.post(path, json=_body(kind), headers=headers)).json() == body
        for table in (
            "speech_voice_drafts",
            "speech_jobs",
            "coordination_jobs",
            "coordination_outbox",
        ):
            assert db.count(table) == 1
        read_path = "/v1/nexus/voice-drafts/" + draft_id
        read = (await http.get(read_path)).json()
        assert read["revision"]["generation_job_id"] == job_id
        assert read["revision"]["model_binding"] == {"id": "voice-model", "revision": "1"}
        for forbidden in ("base64", "feature_vector", "object_key", "internal_model_path"):
            assert forbidden not in json.dumps(read)
        patch = {"expected_metadata_revision": 1, "display_name": "Synthetic renamed"}
        patch_headers = {"Idempotency-Key": "voice-metadata-key"}
        updated = await http.patch(read_path, json=patch, headers=patch_headers)
        assert updated.status_code == 200, updated.text
        assert updated.json()["metadata_revision"] == 2
        assert (
            await http.patch(read_path, json=patch, headers=patch_headers)
        ).json() == updated.json()
        assert (await http.patch(read_path, json=patch)).status_code == 409
        assert (
            await http.patch(read_path, json={**patch, "status": "published"})
        ).status_code == 422
        assert (await http.get("/v1/nexus/voice-drafts/missing-draft")).status_code == 404
        assert (await http.get(read_path, params={"draft_revision": "1"})).status_code == 200
        # rev2 does not exist; an exact selector must 404 instead of echoing rev1.
        assert (await http.get(read_path, params={"draft_revision": "2"})).status_code == 404
        job = db.jobs.get(job_id)
        db.jobs.advance(job_id, "running")
        db.jobs.advance(job_id, "failed", error_code="synthetic_generation_failure")
        failed = await http.get(read_path)
        assert failed.status_code == 200, failed.text
        assert failed.json()["draft"]["status"] == "failed"
        assert failed.json()["revision"]["failure"] == {
            "code": "synthetic_generation_failure",
            "message": "The generation job failed.",
            "retryable": False,
        }
        assert failed.json()["revision"]["input"] == read["revision"]["input"]
        validate_response("getVoiceDraft", 200, {"body": failed.json()})
        assert job.submission.execution_revision == 1
        db.query("UPDATE speech_voice_drafts SET status='published' WHERE draft_id=%s", (draft_id,))
        assert (
            await http.patch(read_path, json={**patch, "expected_metadata_revision": 2})
        ).status_code == 409
        assert (
            await http.patch(read_path, json=patch, headers=patch_headers)
        ).json() == updated.json()


def test_concurrent_same_key_commits_one_draft_and_outbox(voice_db: JobSandbox) -> None:
    def submit(_: int) -> tuple[str, str]:
        draft, job = _provider(voice_db).create(
            "voice_design",
            _body("design"),
            request_id="request-concurrent",
            idempotency_key="concurrent-voice-key",
        )
        return draft["id"], job.job_id

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(submit, range(2)))
    assert results[0] == results[1]
    assert voice_db.count("speech_voice_drafts") == voice_db.count("coordination_outbox") == 1


def test_draft_insert_failure_rolls_back_existing_job_transaction(voice_db: JobSandbox) -> None:
    voice_db.query(
        "ALTER TABLE speech_voice_drafts ADD CONSTRAINT synthetic_rejection CHECK (false)"
    )
    with pytest.raises(JobRejectedError) as rejected:
        _provider(voice_db).create(
            "voice_design", _body("design"), request_id="request-rollback", idempotency_key=None
        )
    # A deterministic constraint refusal is classified separately from changed
    # facts so the HTTP boundary can report an implementation defect.
    assert rejected.value.code == "storage_rejected"
    for table in ("speech_voice_drafts", "speech_jobs", "speech_job_events", "coordination_outbox"):
        assert voice_db.count(table) == 0


async def test_production_lifespan_installs_voice_provider(jobs_db: JobSandbox) -> None:
    for grant in voice_draft_grants(jobs_db.schema, jobs_db.role):
        jobs_db.admin.execute(grant)
    app = create_app(settings=_settings_for(jobs_db))
    async with app.router.lifespan_context(app):
        assert app.state.job_runtime.voice_drafts is not None
        async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
            response = await http.get("/v1/nexus/voice-drafts/missing-draft")
        assert response.status_code == 404
    assert app.state.job_runtime.voice_drafts is None


def test_lost_create_ack_recovers_original_committed_draft(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = PostgresPublicJobs(voice_db.pool)
    original_create = adapter.create

    def lose_ack(job: NewPublicJob) -> JobCreateResult:
        result = original_create(job)
        assert result.outcome == "created"  # Actual PG transaction already committed.
        return JobCreateResult("unknown", error_code="outcome_unknown")

    monkeypatch.setattr(adapter, "create", lose_ack)
    provider = VoiceDrafts(PublicJobs(adapter, adapter), PostgresVoiceDrafts(voice_db.pool))
    with pytest.raises(JobOutcomeUnknownError):
        provider.create(
            "voice_design",
            _body("design"),
            request_id="request-lost-ack",
            idempotency_key="voice-lost-ack-key",
        )
    recovered, job = _provider(voice_db).create(
        "voice_design",
        _body("design"),
        request_id="request-recovered",
        idempotency_key="voice-lost-ack-key",
    )
    assert recovered["id"] == "draft-" + job.job_id
    assert job.submission.request_id == "request-lost-ack"
    assert voice_db.count("speech_voice_drafts") == voice_db.count("coordination_outbox") == 1


def _fail_first_read(
    monkeypatch: pytest.MonkeyPatch, store: PostgresVoiceDrafts, method: str
) -> None:
    """Make one post-commit acknowledgement read fail, then recover."""
    original = getattr(store, method)
    failed = False

    def read(*args: Any) -> Any:
        nonlocal failed
        if not failed:
            failed = True
            raise PublicJobUnavailableError
        return original(*args)

    monkeypatch.setattr(store, method, read)


async def test_post_commit_read_failure_with_a_key_replays_the_original_draft(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed acknowledgement read after commit is outcome unknown, not 503."""
    store = PostgresVoiceDrafts(voice_db.pool)
    _fail_first_read(monkeypatch, store, "get")
    app = create_app(
        settings=_settings(), jobs=voice_db.jobs, voice_drafts=VoiceDrafts(voice_db.jobs, store)
    )
    headers = {"Idempotency-Key": "post-commit-read-key"}
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        lost = await http.post("/v1/nexus/voice-designs", json=_body("design"), headers=headers)
        assert lost.status_code == 503, lost.text
        assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
        assert lost.json()["error"]["retryable"] is True
        assert lost.headers["X-Should-Retry"] == "true"
        validate_response(
            "createVoiceDesign", 503, {"body": lost.json(), "headers": dict(lost.headers)}
        )
        replay = await http.post("/v1/nexus/voice-designs", json=_body("design"), headers=headers)
    assert replay.status_code == 202, replay.text
    # The original key replays the committed draft instead of creating a second.
    assert replay.json()["draft"]["id"] == "draft-" + replay.json()["job"]["id"]
    assert voice_db.count("speech_jobs") == 1
    assert voice_db.count("speech_voice_drafts") == 1
    assert voice_db.count("coordination_outbox") == 1


async def test_post_commit_read_failure_without_a_key_is_not_retryable(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The committed draft is unknown; a keyless caller must not retry blindly."""
    store = PostgresVoiceDrafts(voice_db.pool)
    _fail_first_read(monkeypatch, store, "get")
    app = create_app(
        settings=_settings(), jobs=voice_db.jobs, voice_drafts=VoiceDrafts(voice_db.jobs, store)
    )
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        lost = await http.post("/v1/nexus/voice-designs", json=_body("design"))
    assert lost.status_code == 409, lost.text
    assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
    assert lost.json()["error"]["retryable"] is False
    assert lost.headers["X-Should-Retry"] == "false"
    validate_response(
        "createVoiceDesign", 409, {"body": lost.json(), "headers": dict(lost.headers)}
    )
    # The submission itself committed exactly one draft and Job; no duplicate.
    assert voice_db.count("speech_jobs") == 1
    assert voice_db.count("speech_voice_drafts") == 1


async def test_post_commit_generation_read_failure_with_a_key_replays_the_original_job(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revision read after commit is outcome unknown, not a retryable 503."""
    _seed_provider, draft = _candidate_draft(voice_db)
    store = PostgresVoiceDrafts(voice_db.pool)
    _fail_first_read(monkeypatch, store, "revision")
    app = create_app(
        settings=_settings(), jobs=voice_db.jobs, voice_drafts=VoiceDrafts(voice_db.jobs, store)
    )
    headers = {"Idempotency-Key": "post-commit-generation-key"}
    path = "/v1/nexus/voice-drafts/" + draft["id"] + "/generations"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        lost = await http.post(path, json=_generation_body(draft), headers=headers)
        assert lost.status_code == 503, lost.text
        assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
        assert lost.json()["error"]["retryable"] is True
        validate_response(
            "generateVoiceDraftRevision",
            503,
            {"body": lost.json(), "headers": dict(lost.headers)},
        )
        replay = await http.post(path, json=_generation_body(draft), headers=headers)
    assert replay.status_code == 202, replay.text
    assert replay.json()["revision"]["revision"] == "2"
    assert voice_db.count("speech_jobs") == 2
    assert voice_db.count("speech_voice_draft_revisions") == 2


def _seed_preview_artifact(
    db: JobSandbox,
    artifact_id: str = "preview-synthetic",
    *,
    receipt: str = "receipt-synthetic",
    state: str = "ready",
) -> None:
    db.admin.execute(
        "INSERT INTO speech_artifacts "
        "(artifact_id, workspace_id, artifact_kind, artifact_state, media_type, bytes, "
        "sha256, receipt_id, source_operation_id, object_key, storage_version_id, created_at_us) "
        "VALUES (%s, 'workspace-default', 'preview', %s, 'audio/wav', 128, %s, %s, NULL, %s, "
        "'synthetic-version', 10)",
        (
            artifact_id,
            state,
            "sha256:" + "d" * 64,
            receipt,
            "private/artifacts/workspace-default/" + artifact_id,
        ),
    )


def _candidate_result(
    draft_id: str,
    kind: str,
    *,
    receipt: str | None = "receipt-synthetic",
    previews: list[str] | None = None,
    revision: str = "1",
) -> str:
    result: dict[str, Any] = {
        "kind": "voice_" + kind,
        "voice_draft_id": draft_id,
        "draft_revision": revision,
        "preview_artifact_ids": ["preview-synthetic"] if previews is None else previews,
    }
    if receipt is not None:
        result["receipt_id"] = receipt
    return json.dumps(result)


@pytest.mark.parametrize("kind", ["design", "clone"])
async def test_committed_ready_preview_advances_to_candidate(
    voice_db: JobSandbox, kind: str
) -> None:
    provider = _provider(voice_db)
    draft, job = provider.create(
        "voice_design" if kind == "design" else "voice_clone",
        _body(kind),
        request_id="request-candidate",
        idempotency_key=None,
    )
    _seed_preview_artifact(voice_db)
    voice_db.jobs.advance(job.job_id, "running")
    # Synthetic worker publication facts qualify the projection, not a real engine.
    voice_db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=_candidate_result(draft["id"], kind),
    )
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        read = await http.get("/v1/nexus/voice-drafts/" + draft["id"])
    assert read.status_code == 200, read.text
    assert read.json()["draft"]["status"] == read.json()["revision"]["status"] == "candidate"
    assert read.json()["revision"]["preview_artifact_ids"] == ["preview-synthetic"]
    validate_response("getVoiceDraft", 200, {"body": read.json()})


@pytest.mark.parametrize(
    ("mode", "receipt", "seed_receipt", "seed_state", "seed_artifact"),
    [
        ("missing-receipt", None, "receipt-synthetic", "ready", True),
        ("missing-artifact", "receipt-synthetic", "receipt-synthetic", "ready", False),
        ("wrong-receipt", "receipt-synthetic", "receipt-other", "ready", True),
        ("not-ready", "receipt-synthetic", "receipt-synthetic", "expired", True),
    ],
)
async def test_candidate_requires_a_matching_receipt_and_ready_artifact(
    voice_db: JobSandbox,
    mode: str,
    receipt: str | None,
    seed_receipt: str,
    seed_state: str,
    seed_artifact: bool,
) -> None:
    provider = _provider(voice_db)
    draft, job = provider.create(
        "voice_design",
        _body("design"),
        request_id="request-candidate-" + mode,
        idempotency_key=None,
    )
    if seed_artifact:
        _seed_preview_artifact(voice_db, receipt=seed_receipt, state=seed_state)
    voice_db.jobs.advance(job.job_id, "running")
    voice_db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=_candidate_result(draft["id"], "design", receipt=receipt),
    )
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        read = await http.get("/v1/nexus/voice-drafts/" + draft["id"])
    assert read.status_code == 503, (mode, read.text)
    assert read.json()["error"]["code"] == "voice_draft_unavailable"
    # A refused storage read is not a permission to repeat the same dispatch; the
    # value matches the Job surface's `job_unavailable` (#828 review M5).
    assert read.json()["error"]["retryable"] is False
    validate_response("getVoiceDraft", 503, {"body": read.json(), "headers": dict(read.headers)})


@pytest.mark.parametrize(("seed_artifact", "expected"), [(True, 200), (False, 503)])
async def test_candidate_validation_is_shared_by_get_and_patch(
    voice_db: JobSandbox, seed_artifact: bool, expected: int
) -> None:
    provider = _provider(voice_db)
    draft, job = provider.create(
        "voice_design",
        _body("design"),
        request_id="request-candidate-patch",
        idempotency_key=None,
    )
    if seed_artifact:
        _seed_preview_artifact(voice_db)
    voice_db.jobs.advance(job.job_id, "running")
    voice_db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=_candidate_result(draft["id"], "design"),
    )
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    path = "/v1/nexus/voice-drafts/" + draft["id"]
    before = voice_db.query(
        "SELECT display_name, metadata_revision FROM speech_voice_drafts WHERE draft_id=%s",
        (draft["id"],),
    )[0]
    assert before == {"display_name": "Voice design", "metadata_revision": 1}
    headers = {"Idempotency-Key": "candidate-patch-key"}
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        read = await http.get(path)
        patch = await http.patch(
            path,
            json={"expected_metadata_revision": 1, "display_name": "Candidate voice"},
            headers=headers,
        )
        replay = await http.patch(
            path,
            json={"expected_metadata_revision": 1, "display_name": "Candidate voice"},
            headers=headers,
        )
    assert read.status_code == patch.status_code == replay.status_code == expected, (
        read.text,
        patch.text,
        replay.text,
    )
    after = voice_db.query(
        "SELECT display_name, metadata_revision FROM speech_voice_drafts WHERE draft_id=%s",
        (draft["id"],),
    )[0]
    if expected == 200:
        assert read.json()["draft"]["status"] == "candidate"
        assert patch.json()["status"] == "candidate"
        assert patch.json()["head_revision"] == "1"
        assert read.json()["revision"]["preview_artifact_ids"] == ["preview-synthetic"]
        assert after == {"display_name": "Candidate voice", "metadata_revision": 2}
        assert voice_db.count("speech_voice_metadata_commands") == 1
        assert replay.json() == patch.json()
        validate_response("getVoiceDraft", 200, {"body": read.json()})
        validate_response("updateVoiceDraftMetadata", 200, {"body": patch.json()})
    else:
        for body in (read.json(), patch.json(), replay.json()):
            assert body["error"]["code"] == "voice_draft_unavailable"
            # A refused storage read is not a permission to repeat the same dispatch; the
            # value matches the Job surface's `job_unavailable` (#828 review M5).
            assert body["error"]["retryable"] is False
        assert after == before
        assert voice_db.count("speech_voice_metadata_commands") == 0
        validate_response(
            "getVoiceDraft", 503, {"body": read.json(), "headers": dict(read.headers)}
        )
        validate_response(
            "updateVoiceDraftMetadata",
            503,
            {"body": patch.json(), "headers": dict(patch.headers)},
        )


async def test_keyed_patch_receipt_does_not_copy_large_input(voice_db: JobSandbox) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    body = {
        "model": "voice-model",
        "input": {
            "reference_audio_asset_id": "synthetic-reference",
            "source_use_confirmed": True,
            "reference_text": "声" * 10000,
            "preview_text": "音" * 2000,
        },
    }
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post("/v1/nexus/voice-clones", json=body)
        assert created.status_code == 202, created.text
        draft_id = created.json()["draft"]["id"]
        input_bytes = db.query(
            "SELECT OCTET_LENGTH(input_json) AS n FROM speech_voice_drafts WHERE draft_id=%s",
            (draft_id,),
        )[0]["n"]
        assert input_bytes > 36_000, input_bytes
        headers = {"Idempotency-Key": "large-input-patch-key"}
        patch = await http.patch(
            "/v1/nexus/voice-drafts/" + draft_id,
            json={"expected_metadata_revision": 1, "display_name": "Large input voice"},
            headers=headers,
        )
        assert patch.status_code == 200, patch.text
        validate_response("updateVoiceDraftMetadata", 200, {"body": patch.json()})
        assert patch.json()["metadata_revision"] == 2
        receipt = db.query(
            "SELECT OCTET_LENGTH(result_json) AS n FROM speech_voice_metadata_commands "
            "WHERE draft_id=%s",
            (draft_id,),
        )[0]["n"]
        assert 2 <= receipt <= 8192, receipt
        replay = await http.patch(
            "/v1/nexus/voice-drafts/" + draft_id,
            json={"expected_metadata_revision": 1, "display_name": "Large input voice"},
            headers=headers,
        )
        assert replay.status_code == 200, replay.text
        assert replay.json() == patch.json()
    assert db.count("speech_voice_drafts") == 1
    assert db.count("speech_voice_metadata_commands") == 1
    row = db.query(
        "SELECT display_name, metadata_revision FROM speech_voice_drafts WHERE draft_id=%s",
        (draft_id,),
    )[0]
    assert row == {"display_name": "Large input voice", "metadata_revision": 2}


@pytest.mark.parametrize(
    ("reference_text", "preview_text"),
    [
        ("中" * 10000, "文" * 2000),
        ("😀" * 10000, "🎤" * 2000),
    ],
)
async def test_utf8_voice_input_at_the_storage_boundary(
    voice_db: JobSandbox, reference_text: str, preview_text: str
) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    body = {
        "model": "voice-model",
        "input": {
            "reference_audio_asset_id": "synthetic-reference",
            "source_use_confirmed": True,
            "reference_text": reference_text,
            "preview_text": preview_text,
        },
    }
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post("/v1/nexus/voice-clones", json=body)
        assert created.status_code == 202, created.text
        validate_response(
            "createVoiceClone",
            202,
            {"body": created.json(), "headers": dict(created.headers)},
        )
        read = await http.get("/v1/nexus/voice-drafts/" + created.json()["draft"]["id"])
    assert read.status_code == 200, read.text
    assert read.json()["revision"]["input"]["reference_text"] == reference_text
    assert read.json()["revision"]["input"]["preview_text"] == preview_text
    stored = db.query("SELECT OCTET_LENGTH(input_json) AS n FROM speech_voice_drafts")[0]
    assert 36000 < int(stored["n"]) <= 65536


async def test_mixed_voice_asr_tts_batch_does_not_poison_supported_claims(
    voice_db: JobSandbox,
) -> None:
    db = voice_db
    tts = db.jobs.submit(
        {
            "kind": "tts",
            "model": "tts-quality",
            "input": {"text": "synthetic"},
            "voice": {"id": "voice-vivian", "revision": "2"},
        },
        request_id="request-mixed-tts",
        idempotency_key=None,
    )
    asr = db.jobs.submit(
        {"kind": "asr", "model": "asr-model", "input": {}},
        request_id="request-mixed-asr",
        idempotency_key=None,
    )
    _draft, voice = _provider(db).create(
        "voice_design",
        _body("design"),
        request_id="request-mixed-voice",
        idempotency_key=None,
    )
    queue = PostgresDispatchQueue(db.pool)
    claims = await queue.claim_due("worker-mixed", 30_000, 10)
    assert {claim.job.kind for claim in claims} == {"asr", "tts"}
    assert {claim.job.job_id for claim in claims} == {tts.job_id, asr.job_id}
    assert voice.job_id not in {claim.job.job_id for claim in claims}
    row = db.query("SELECT job_state FROM coordination_jobs WHERE job_id=%s", (voice.job_id,))[0]
    assert row["job_state"] == "pending"
    # The unsupported row stays pending and cannot fail or starve later claims.
    assert await queue.claim_due("worker-mixed-2", 30_000, 10) == []


async def test_http_lost_create_ack_with_key_replays_the_committed_draft(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = PostgresPublicJobs(voice_db.pool)
    original_create = adapter.create
    state = {"lost": False}

    def lose_ack(job: NewPublicJob) -> JobCreateResult:
        result = original_create(job)
        if not state["lost"] and result.outcome == "created":
            state["lost"] = True
            return JobCreateResult("unknown", error_code="outcome_unknown")
        return result

    monkeypatch.setattr(adapter, "create", lose_ack)
    provider = VoiceDrafts(PublicJobs(adapter, adapter), PostgresVoiceDrafts(voice_db.pool))
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    headers = {"Idempotency-Key": "http-lost-ack-key"}
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        lost = await http.post("/v1/nexus/voice-designs", json=_body("design"), headers=headers)
        assert lost.status_code == 503, lost.text
        assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
        assert lost.json()["error"]["retryable"] is True
        assert lost.headers["X-Should-Retry"] == "true"
        validate_response(
            "createVoiceDesign", 503, {"body": lost.json(), "headers": dict(lost.headers)}
        )
        replay = await http.post("/v1/nexus/voice-designs", json=_body("design"), headers=headers)
        assert replay.status_code == 202, replay.text
        assert replay.json()["draft"]["id"] == "draft-" + replay.json()["job"]["id"]
        assert voice_db.count("speech_voice_drafts") == voice_db.count("speech_jobs") == 1
        different = await http.post(
            "/v1/nexus/voice-designs",
            json=_body("design"),
            headers={"Idempotency-Key": "http-other-key"},
        )
        assert different.status_code == 202, different.text
        assert different.json()["draft"]["id"] != replay.json()["draft"]["id"]
        assert voice_db.count("speech_voice_drafts") == 2


async def test_http_lost_create_ack_without_key_is_not_retryable(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = PostgresPublicJobs(voice_db.pool)
    original_create = adapter.create
    state = {"lost": False}

    def lose_ack(job: NewPublicJob) -> JobCreateResult:
        result = original_create(job)
        if not state["lost"] and result.outcome == "created":
            state["lost"] = True
            return JobCreateResult("unknown", error_code="outcome_unknown")
        return result

    monkeypatch.setattr(adapter, "create", lose_ack)
    provider = VoiceDrafts(PublicJobs(adapter, adapter), PostgresVoiceDrafts(voice_db.pool))
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        lost = await http.post("/v1/nexus/voice-designs", json=_body("design"))
        assert lost.status_code == 409, lost.text
        assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
        assert lost.json()["error"]["retryable"] is False
        assert lost.headers["X-Should-Retry"] == "false"
        validate_response(
            "createVoiceDesign", 409, {"body": lost.json(), "headers": dict(lost.headers)}
        )
        resubmitted = await http.post("/v1/nexus/voice-designs", json=_body("design"))
        assert resubmitted.status_code == 202, resubmitted.text
        assert voice_db.count("speech_voice_drafts") == 2
        drafts = {
            row["draft_id"] for row in voice_db.query("SELECT draft_id FROM speech_voice_drafts")
        }
        assert resubmitted.json()["draft"]["id"] in drafts


@pytest.mark.parametrize("kind", ["design", "clone"])
@pytest.mark.parametrize("language", ["", "   ", "x" * 36])
async def test_blank_or_overlong_language_is_rejected_before_persistence(
    voice_db: JobSandbox, kind: str, language: str
) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    path = "/v1/nexus/voice-" + ("designs" if kind == "design" else "clones")
    body = _body(kind)
    body["input"]["language"] = language
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.post(path, json=body)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "voice_draft_invalid_request"
    assert db.count("speech_voice_drafts") == 0
    assert db.count("speech_jobs") == 0


@pytest.mark.parametrize("kind", ["design", "clone"])
@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("auto", "auto"),
        ("zh-CN", "zh-CN"),
        ("EN-US", "en-US"),
        ("en-US", "en-US"),
        ("english", "und"),
        ("x!", "und"),
    ],
)
async def test_language_accepts_any_contract_string(
    voice_db: JobSandbox, kind: str, language: str, expected: str
) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    path = "/v1/nexus/voice-" + ("designs" if kind == "design" else "clones")
    body = _body(kind)
    body["input"]["language"] = language
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post(path, json=body)
        assert created.status_code == 202, created.text
        validate_response(
            "createVoiceDesign" if kind == "design" else "createVoiceClone",
            202,
            {"body": created.json(), "headers": dict(created.headers)},
        )
        read = await http.get("/v1/nexus/voice-drafts/" + created.json()["draft"]["id"])
    assert read.status_code == 200, read.text
    assert read.json()["revision"]["input"]["language"] == expected
    assert db.count("speech_voice_drafts") == db.count("speech_jobs") == 1


@pytest.mark.parametrize("kind", ["voice_design", "voice_clone"])
async def test_generic_jobs_endpoint_creates_one_draft_and_replays_it(
    voice_db: JobSandbox, kind: str
) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    payload = {
        "kind": kind,
        "model": "voice-model",
        "input": _body("design" if kind == "voice_design" else "clone")["input"],
    }
    headers = {"Idempotency-Key": "generic-" + kind}
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        first = await http.post("/v1/nexus/jobs", json=payload, headers=headers)
        assert first.status_code == 202, first.text
        parse_contract("Job", first.json())
        job_id = first.json()["id"]
        assert db.count("speech_jobs") == 1
        assert db.count("speech_voice_drafts") == 1
        draft = await http.get("/v1/nexus/voice-drafts/draft-" + job_id)
        assert draft.status_code == 200, draft.text
        assert draft.json()["revision"]["kind"] == kind.removeprefix("voice_")
        replay = await http.post("/v1/nexus/jobs", json=payload, headers=headers)
        assert replay.status_code == 202, replay.text
        assert replay.json()["id"] == job_id
        assert db.count("speech_jobs") == db.count("speech_voice_drafts") == 1


@pytest.mark.parametrize("state", ["cancelled", "expired"])
async def test_cancelled_and_expired_generations_name_their_failure(
    voice_db: JobSandbox, state: str
) -> None:
    db = voice_db
    app = create_app(settings=_settings(), jobs=db.jobs, voice_drafts=_provider(db))
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post("/v1/nexus/voice-designs", json=_body("design"))
        assert created.status_code == 202, created.text
        job_id = created.json()["job"]["id"]
        if state == "cancelled":
            db.jobs.advance(job_id, "running")
        db.jobs.advance(job_id, cast(JobState, state))
        read = await http.get("/v1/nexus/voice-drafts/" + created.json()["draft"]["id"])
    assert read.status_code == 200, read.text
    assert read.json()["draft"]["status"] == "failed"
    assert read.json()["revision"]["failure"]["code"] == "voice_generation_" + state
    validate_response("getVoiceDraft", 200, {"body": read.json()})


def _candidate_draft(db: JobSandbox, kind: str = "design") -> tuple[VoiceDrafts, dict[str, Any]]:
    provider = _provider(db)
    draft, job = provider.create(
        "voice_design" if kind == "design" else "voice_clone",
        _body(kind),
        request_id="request-candidate-" + kind,
        idempotency_key=None,
    )
    _seed_preview_artifact(db)
    db.jobs.advance(job.job_id, "running")
    db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=_candidate_result(draft["id"], kind),
    )
    return provider, draft


def _generation_body(draft: dict[str, Any], kind: str = "design") -> dict[str, Any]:
    return {
        "expected_draft_revision": draft["head_revision"],
        "model": "voice-model",
        "input": _body(kind)["input"],
    }


def test_generate_appends_one_revision_and_replays_after_head_advance(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    first, first_job = provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-generate-1",
        idempotency_key="generate-key-1",
    )
    assert first["revision"]["revision"] == "2"
    assert first["draft"]["head_revision"] == "2"
    assert first_job.kind == "voice_design"
    assert voice_db.count("speech_voice_draft_revisions") == 2
    assert voice_db.count("speech_jobs") == 2
    assert voice_db.count("coordination_outbox") == 2

    # Make revision 2 a candidate, then append revision 3 through the same
    # draft head; the first key must still replay revision 2 and Job 2.
    _seed_preview_artifact(voice_db, "preview-revision-2", receipt="receipt-revision-2")
    voice_db.jobs.advance(first_job.job_id, "running")
    voice_db.jobs.advance(
        first_job.job_id,
        "succeeded",
        result_json=_candidate_result(
            draft["id"],
            "design",
            receipt="receipt-revision-2",
            previews=["preview-revision-2"],
            revision="2",
        ),
    )
    second, _second_job = provider.generate(
        first["draft"]["id"],
        _generation_body(first["draft"]),
        request_id="request-generate-2",
        idempotency_key="generate-key-2",
    )
    assert second["revision"]["revision"] == "3"
    assert second["draft"]["head_revision"] == "3"

    replay, replay_job = provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-generate-replay",
        idempotency_key="generate-key-1",
    )
    assert replay_job.job_id == first_job.job_id
    assert replay["revision"]["revision"] == "2"
    assert replay["draft"]["head_revision"] == "3"
    assert voice_db.count("speech_voice_draft_revisions") == 3
    assert voice_db.count("speech_jobs") == 3

    with pytest.raises(VoiceDraftStaleRevisionError):
        provider.generate(
            draft["id"],
            _generation_body(draft),
            request_id="request-generate-stale",
            idempotency_key=None,
        )
    with pytest.raises(VoiceDraftNotFoundError):
        provider.generate(
            "draft-missing",
            _generation_body(draft),
            request_id="request-generate-missing",
            idempotency_key=None,
        )


def _validation_document(draft_id: str, revision: str = "1") -> dict[str, Any]:
    return {
        "resource_type": "voice_validation",
        "id": "validation-1",
        "object": "nexus.voice_validation",
        "draft_id": draft_id,
        "draft_revision": revision,
        "validation_set_revision": "1",
        "model_binding": {"id": "voice-model", "revision": "1"},
        "status": "passed",
        "checks": [
            {"name": "new_text_reuse", "required": True, "status": "passed"},
            {"name": "reusable_tts", "required": True, "status": "passed"},
        ],
        "publication_eligible": True,
        "created_at": "2026-10-24T12:00:00Z",
    }


def _seed_validation_report(
    db: JobSandbox, artifact_id: str, receipt: str, *, state: str = "ready"
) -> None:
    db.admin.execute(
        "INSERT INTO speech_artifacts "
        "(artifact_id, workspace_id, artifact_kind, artifact_state, media_type, bytes, "
        "sha256, receipt_id, source_operation_id, object_key, storage_version_id, created_at_us) "
        "VALUES (%s, 'workspace-default', 'validation_report', %s, 'application/json', "
        "128, %s, %s, NULL, %s, 'synthetic-version', 10)",
        (
            artifact_id,
            state,
            "sha256:" + "f" * 64,
            receipt,
            "private/artifacts/workspace-default/" + artifact_id,
        ),
    )


def test_validate_targets_a_candidate_revision_and_replays(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    body = {
        "expected_draft_revision": "1",
        "validation_set_revision": "1",
    }
    first = provider.validate(
        draft["id"], body, request_id="request-validate-1", idempotency_key="validate-key-1"
    )
    assert first.kind == "voice_validation"
    assert first.model_id == "voice-model"
    replay = provider.validate(
        draft["id"],
        body,
        request_id="request-validate-replay",
        idempotency_key="validate-key-1",
    )
    assert replay.job_id == first.job_id
    assert voice_db.count("speech_jobs") == 2

    # A pending next head is not a candidate, and a later head makes revision 1
    # stale; both refusals happen before a second Job is written.
    second, _second_job = provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-validate-next",
        idempotency_key="validate-next-key",
    )
    with pytest.raises(VoiceDraftStaleRevisionError):
        provider.validate(
            draft["id"], body, request_id="request-validate-stale", idempotency_key=None
        )
    with pytest.raises(VoiceDraftNotCandidateError):
        provider.validate(
            second["draft"]["id"],
            {
                "expected_draft_revision": second["draft"]["head_revision"],
                "validation_set_revision": "1",
            },
            request_id="request-validate-pending",
            idempotency_key=None,
        )
    assert voice_db.count("speech_jobs") == 3

    # Readback authority is the committed report Artifact, not the result text.
    _seed_validation_report(voice_db, "validation-report-1", "validation-receipt-1")
    voice_db.jobs.advance(first.job_id, "running")
    voice_db.jobs.advance(
        first.job_id,
        "succeeded",
        result_json=json.dumps(
            {
                "kind": "voice_validation",
                "validation": _validation_document(draft["id"]),
                "validation_report_artifact_id": "validation-report-1",
                "receipt_id": "validation-receipt-1",
            }
        ),
    )
    succeeded = voice_db.jobs.get(first.job_id)
    assert succeeded is not None
    facts = voice_db.jobs.artifacts(succeeded)
    assert [fact.artifact_id for fact in facts] == ["validation-report-1"]
    page = voice_db.jobs.artifacts_page([succeeded])
    assert [fact.artifact_id for fact in page[0]] == ["validation-report-1"]


async def test_http_generate_and_validate_expose_revision_contract(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    generation = {
        "expected_draft_revision": "1",
        "model": "voice-model",
        "input": _body("design")["input"],
    }
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/generations",
            json=generation,
            headers={"Idempotency-Key": "http-generate-key"},
        )
        assert created.status_code == 202, created.text
        validate_response(
            "generateVoiceDraftRevision",
            202,
            {"body": created.json(), "headers": dict(created.headers)},
        )
        assert created.json()["revision"]["revision"] == "2"
        assert created.json()["job"]["kind"] == "voice_design"
        replay = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/generations",
            json=generation,
            headers={"Idempotency-Key": "http-generate-key"},
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["job"]["id"] == created.json()["job"]["id"]
        assert voice_db.count("speech_voice_draft_revisions") == 2

        stale = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/generations",
            json={**generation, "expected_draft_revision": "1"},
        )
        assert stale.status_code == 409, stale.text
        validate_response(
            "generateVoiceDraftRevision",
            409,
            {"body": stale.json(), "headers": dict(stale.headers)},
        )

        missing = await http.post(
            "/v1/nexus/voice-drafts/draft-missing/generations",
            json=generation,
        )
        assert missing.status_code == 404, missing.text
        unknown_revision = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/generations",
            json={**generation, "expected_draft_revision": "9"},
        )
        assert unknown_revision.status_code == 409, unknown_revision.text
        unknown_validation = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/validations",
            json={"expected_draft_revision": "9", "validation_set_revision": "1"},
        )
        assert unknown_validation.status_code == 409, unknown_validation.text

        _seed_preview_artifact(
            voice_db, "preview-http-revision-2", receipt="receipt-http-revision-2"
        )
        generated = voice_db.jobs.get(created.json()["job"]["id"])
        assert generated is not None
        voice_db.jobs.advance(generated.job_id, "running")
        voice_db.jobs.advance(
            generated.job_id,
            "succeeded",
            result_json=_candidate_result(
                draft["id"],
                "design",
                receipt="receipt-http-revision-2",
                previews=["preview-http-revision-2"],
                revision="2",
            ),
        )
        validation = {"expected_draft_revision": "2", "validation_set_revision": "1"}
        accepted = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/validations",
            json=validation,
            headers={"Idempotency-Key": "http-validation-key"},
        )
        assert accepted.status_code == 202, accepted.text
        validate_response(
            "validateVoiceDraftRevision",
            202,
            {"body": accepted.json(), "headers": dict(accepted.headers)},
        )
        assert accepted.json()["kind"] == "voice_validation"
        validation_replay = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/validations",
            json=validation,
            headers={"Idempotency-Key": "http-validation-key"},
        )
        assert validation_replay.status_code == 202
        assert validation_replay.json()["id"] == accepted.json()["id"]

        stale_validation = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
        assert stale_validation.status_code == 409, stale_validation.text

        pending, _ = provider.create(
            "voice_design",
            _body("design"),
            request_id="request-http-pending",
            idempotency_key=None,
        )
        not_candidate = await http.post(
            "/v1/nexus/voice-drafts/" + pending["id"] + "/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
        assert not_candidate.status_code == 422, not_candidate.text
        assert not_candidate.json()["error"]["code"] == "voice_draft_not_candidate"


@pytest.mark.parametrize(
    ("artifact_receipt", "state"),
    [("other-receipt", "ready"), ("validation-receipt-negative", "expired")],
)
def test_validation_report_readback_requires_matching_ready_artifact(
    voice_db: JobSandbox, artifact_receipt: str, state: str
) -> None:
    provider, draft = _candidate_draft(voice_db)
    job = provider.validate(
        draft["id"],
        {"expected_draft_revision": "1", "validation_set_revision": "1"},
        request_id="request-validation-negative",
        idempotency_key=None,
    )
    _seed_validation_report(voice_db, "validation-report-negative", artifact_receipt, state=state)
    voice_db.jobs.advance(job.job_id, "running")
    voice_db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=json.dumps(
            {
                "kind": "voice_validation",
                "validation": _validation_document(draft["id"]),
                "validation_report_artifact_id": "validation-report-negative",
                "receipt_id": "validation-receipt-negative",
            }
        ),
    )
    succeeded = voice_db.jobs.get(job.job_id)
    assert succeeded is not None
    with pytest.raises(PublicJobUnavailableError):
        voice_db.jobs.artifacts(succeeded)


def test_generate_store_replay_survives_a_missed_precheck(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    body = _generation_body(draft)
    first, first_job = provider.generate(
        draft["id"], body, request_id="request-race-1", idempotency_key="generate-race-key"
    )
    assert first["revision"]["revision"] == "2"
    # Simulate the application's first lookup missing a concurrent commit. The
    # adapter must still decide replay before the draft lock, or this becomes stale.
    monkeypatch.setattr(PublicJobs, "_find_original", lambda *args, **kwargs: None)
    replay, replay_job = provider.generate(
        draft["id"], body, request_id="request-race-2", idempotency_key="generate-race-key"
    )
    assert replay_job.job_id == first_job.job_id
    assert replay["revision"]["revision"] == "2"
    assert voice_db.count("speech_voice_draft_revisions") == 2


def test_revision_insert_failure_rolls_back_job_outbox_and_head(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    monkeypatch.setattr(
        "speechnexus_backend.speech.infrastructure.public_jobs_postgres._next_revision",
        lambda _current: "0",
    )
    with pytest.raises(JobRejectedError):
        provider.generate(
            draft["id"],
            _generation_body(draft),
            request_id="request-revision-rollback",
            idempotency_key=None,
        )
    assert voice_db.count("speech_jobs") == 1
    assert voice_db.count("speech_voice_draft_revisions") == 1
    assert voice_db.count("coordination_outbox") == 1
    read = provider.get(draft["id"])
    assert read["draft"]["head_revision"] == "1"


async def test_generic_validation_job_derives_binding_and_maps_refusals(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    body = {
        "kind": "voice_validation",
        "input": {
            "voice_draft_id": draft["id"],
            "draft_revision": "1",
            "validation_set_revision": "1",
        },
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        accepted = await http.post(
            "/v1/nexus/jobs", json=body, headers={"Idempotency-Key": "generic-validation-key"}
        )
        assert accepted.status_code == 202, accepted.text
        parse_contract("Job", accepted.json())
        assert accepted.json()["kind"] == "voice_validation"
        assert accepted.json()["effective_configuration"]["models"]["voice"] == {
            "id": "voice-model",
            "revision": "1",
        }
        replay = await http.post(
            "/v1/nexus/jobs", json=body, headers={"Idempotency-Key": "generic-validation-key"}
        )
        assert replay.status_code == 202, replay.text
        assert replay.json()["id"] == accepted.json()["id"]
        assert voice_db.count("speech_jobs") == 2

        missing = await http.post(
            "/v1/nexus/jobs",
            json={
                "kind": "voice_validation",
                "input": {
                    "voice_draft_id": draft["id"],
                    "draft_revision": "9",
                    "validation_set_revision": "1",
                },
            },
        )
        assert missing.status_code == 404, missing.text
        parse_contract("ErrorResponse", missing.json())

        next_revision, _next_job = provider.generate(
            draft["id"],
            _generation_body(draft),
            request_id="request-generic-next",
            idempotency_key="generic-next-key",
        )
        stale = await http.post("/v1/nexus/jobs", json=body)
        assert stale.status_code == 409, stale.text
        parse_contract("ErrorResponse", stale.json())
        pending = await http.post(
            "/v1/nexus/jobs",
            json={
                "kind": "voice_validation",
                "input": {
                    "voice_draft_id": draft["id"],
                    "draft_revision": next_revision["draft"]["head_revision"],
                    "validation_set_revision": "1",
                },
            },
        )
        assert pending.status_code == 422, pending.text
        parse_contract("ErrorResponse", pending.json())


async def test_malformed_validation_result_reads_as_unavailable(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    job = provider.validate(
        draft["id"],
        {"expected_draft_revision": "1", "validation_set_revision": "1"},
        request_id="request-malformed-validation",
        idempotency_key=None,
    )
    _seed_validation_report(voice_db, "validation-report-malformed", "validation-receipt-malformed")
    voice_db.jobs.advance(job.job_id, "running")
    voice_db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=json.dumps(
            {
                "kind": "voice_validation",
                "validation_report_artifact_id": "validation-report-malformed",
                "receipt_id": "validation-receipt-malformed",
            }
        ),
    )
    succeeded = voice_db.jobs.get(job.job_id)
    assert succeeded is not None
    with pytest.raises(PublicJobUnavailableError):
        voice_db.jobs.artifacts(succeeded)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.get("/v1/nexus/jobs/" + job.job_id)
        assert response.status_code == 503, response.text
        parse_contract("ErrorResponse", response.json())


def test_stale_revision_store_guard_rejects_a_missed_precheck(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create_revision
    captured: dict[str, NewPublicJob] = {}

    def capture(job: NewPublicJob, **kwargs: Any) -> Any:
        captured.setdefault("job", job)
        return original(job, **kwargs)

    monkeypatch.setattr(store, "create_revision", capture)
    provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-store-cas-1",
        idempotency_key=None,
    )
    monkeypatch.setattr(store, "create_revision", original)
    probe = replace(captured["job"], job_id="job-stale-revision-probe")
    result = original(probe, draft_id=draft["id"], expected_revision="1")
    assert result.outcome == "stale", result
    assert voice_db.count("speech_voice_draft_revisions") == 2


def test_validation_target_is_relocked_before_insert(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create
    captured: dict[str, NewPublicJob] = {}

    def capture(job: NewPublicJob) -> Any:
        captured.setdefault("job", job)
        return original(job)

    monkeypatch.setattr(store, "create", capture)
    provider.validate(
        draft["id"],
        {"expected_draft_revision": "1", "validation_set_revision": "1"},
        request_id="request-store-validation-1",
        idempotency_key=None,
    )
    monkeypatch.setattr(store, "create", original)
    provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-store-validation-next",
        idempotency_key=None,
    )
    probe = replace(captured["job"], job_id="job-stale-validation-probe")
    result = original(probe)
    assert result.outcome == "rejected"
    assert result.error_code == "stale"
    assert voice_db.count("speech_jobs") == 3


@pytest.mark.parametrize(
    ("changed_fact", "expected_code"),
    [("preview", "job_rejected"), ("generation_state", "not_candidate")],
)
def test_validation_window_recheck_rejects_a_changed_candidate(
    voice_db: JobSandbox,
    monkeypatch: pytest.MonkeyPatch,
    changed_fact: str,
    expected_code: str,
) -> None:
    """A fact changed between prepare and insert must not be admitted.

    The candidate is prepared while every fact is valid, then the committed
    fact changes before the same prepared request reaches ``create``. Only the
    locked re-read can see it; without it the insert succeeds with stale
    evidence.
    """
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create
    captured: dict[str, NewPublicJob] = {}

    def capture(job: NewPublicJob) -> Any:
        captured.setdefault("job", job)
        return original(job)

    monkeypatch.setattr(store, "create", capture)
    provider.validate(
        draft["id"],
        {"expected_draft_revision": "1", "validation_set_revision": "1"},
        request_id="request-window-validation",
        idempotency_key=None,
    )
    monkeypatch.setattr(store, "create", original)
    assert voice_db.count("speech_jobs") == 2
    if changed_fact == "preview":
        voice_db.admin.execute(
            "UPDATE speech_artifacts SET artifact_state = 'expired' "
            "WHERE artifact_id = 'preview-synthetic'"
        )
    else:
        # ``succeeded`` is terminal, so the state machine forbids this move;
        # bypass only its guard to simulate the impossible fact change.
        voice_db.admin.execute("ALTER TABLE speech_jobs DISABLE TRIGGER USER")
        try:
            voice_db.admin.execute(
                "UPDATE speech_jobs SET state = 'failed', error_code = 'synthetic_window', "
                "result_json = NULL "
                "WHERE job_id = (SELECT generation_job_id FROM speech_voice_draft_revisions "
                "WHERE draft_id = %s AND revision = '1')",
                (draft["id"],),
            )
        finally:
            voice_db.admin.execute("ALTER TABLE speech_jobs ENABLE TRIGGER USER")
    probe = replace(captured["job"], job_id="job-window-validation-probe")
    result = original(probe)
    assert result.outcome == "rejected"
    assert result.error_code == expected_code
    assert voice_db.count("speech_jobs") == 2
    assert voice_db.count("speech_voice_draft_revisions") == 1


def test_validate_store_replay_survives_a_missed_precheck(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create
    captured: dict[str, NewPublicJob] = {}

    def capture(job: NewPublicJob) -> Any:
        captured.setdefault("job", job)
        return original(job)

    body = {"expected_draft_revision": "1", "validation_set_revision": "1"}
    monkeypatch.setattr(store, "create", capture)
    first = provider.validate(
        draft["id"],
        body,
        request_id="request-validation-replay-1",
        idempotency_key="validation-replay-key",
    )
    monkeypatch.setattr(store, "create", original)
    assert voice_db.count("speech_jobs") == 2
    assert voice_db.count("speech_voice_draft_revisions") == 1

    # Advance the head: revision 1 is no longer current.
    provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-validation-replay-next",
        idempotency_key=None,
    )
    assert voice_db.count("speech_jobs") == 3
    assert voice_db.count("speech_voice_draft_revisions") == 2

    replay = provider.validate(
        draft["id"],
        body,
        request_id="request-validation-replay-2",
        idempotency_key="validation-replay-key",
    )
    assert replay.job_id == first.job_id
    assert voice_db.count("speech_jobs") == 3
    assert voice_db.count("speech_voice_draft_revisions") == 2

    # The application's early lookup can miss a concurrent commit. Prepare
    # rejects the now-stale head before the store is called, so the store-level
    # replay-before-lock rule is only observable at this boundary: the same
    # prepared request must replay the original Job instead of a stale refusal
    # or a second Job.
    probe = replace(captured["job"], job_id="job-replay-validation-probe")
    result = original(probe)
    assert result.outcome == "replayed"
    assert result.job is not None and result.job.job_id == first.job_id
    assert voice_db.count("speech_jobs") == 3
    assert voice_db.count("speech_voice_draft_revisions") == 2


def _preview_body(revision: str = "1", text: str = "Synthetic preview") -> dict[str, Any]:
    return {"expected_draft_revision": revision, "text": text}


def test_preview_submits_one_fixed_job_and_replays_after_head_advance(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    body = {**_preview_body(), "model": "voice-model"}
    first = provider.preview(
        draft["id"], body, request_id="request-preview-1", idempotency_key="preview-key-1"
    )
    assert first.kind == "voice_preview"
    assert first.state == "pending"
    assert first.model_id == "voice-model"
    # The preview is a Job only: no revision row and no head move.
    assert voice_db.count("speech_jobs") == 2
    assert voice_db.count("speech_voice_draft_revisions") == 1
    head = voice_db.query(
        "SELECT head_revision FROM speech_voice_drafts WHERE draft_id=%s", (draft["id"],)
    )[0]["head_revision"]
    assert head == "1"

    replay = provider.preview(
        draft["id"], body, request_id="request-preview-replay", idempotency_key="preview-key-1"
    )
    assert replay.job_id == first.job_id
    assert voice_db.count("speech_jobs") == 2

    # Advance the head, then replay with the original key: the replay is
    # decided before the draft row lock, so the original Job still comes back.
    provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-preview-next",
        idempotency_key="preview-next-key",
    )
    replay_after = provider.preview(
        draft["id"], body, request_id="request-preview-after", idempotency_key="preview-key-1"
    )
    assert replay_after.job_id == first.job_id
    assert voice_db.count("speech_jobs") == 3

    with pytest.raises(VoiceDraftStaleRevisionError):
        provider.preview(
            draft["id"],
            body,
            request_id="request-preview-stale",
            idempotency_key=None,
        )
    # An existing draft with an unknown revision is an invalid target, not a
    # missing draft: 404 is reserved for the resource itself.
    with pytest.raises(VoiceInputInvalidError):
        provider.preview(
            draft["id"],
            _preview_body("9"),
            request_id="request-preview-revision-missing",
            idempotency_key=None,
        )
    with pytest.raises(VoiceDraftNotFoundError):
        provider.preview(
            "draft-missing",
            body,
            request_id="request-preview-draft-missing",
            idempotency_key=None,
        )


def test_preview_requires_a_succeeded_generation_and_ready_preview(
    voice_db: JobSandbox,
) -> None:
    provider = _provider(voice_db)
    draft, job = provider.create(
        "voice_design",
        _body("design"),
        request_id="request-preview-candidate",
        idempotency_key=None,
    )
    body = _preview_body()
    with pytest.raises(VoiceDraftNotCandidateError):
        provider.preview(
            draft["id"], body, request_id="request-preview-pending", idempotency_key=None
        )
    voice_db.jobs.advance(job.job_id, "running")
    voice_db.jobs.advance(
        job.job_id, "succeeded", result_json=_candidate_result(draft["id"], "design")
    )
    # The succeeded result names an Artifact that is not committed yet.
    with pytest.raises(PublicJobUnavailableError):
        provider.preview(
            draft["id"], body, request_id="request-preview-no-artifact", idempotency_key=None
        )
    # A ready preview carrying another receipt is not the committed one.
    _seed_preview_artifact(voice_db, receipt="receipt-other")
    with pytest.raises(PublicJobUnavailableError):
        provider.preview(
            draft["id"], body, request_id="request-preview-wrong-receipt", idempotency_key=None
        )
    voice_db.admin.execute("DELETE FROM speech_artifacts WHERE artifact_id='preview-synthetic'")
    _seed_preview_artifact(voice_db)
    accepted = provider.preview(
        draft["id"], body, request_id="request-preview-ready", idempotency_key=None
    )
    assert accepted.kind == "voice_preview"
    assert voice_db.count("speech_jobs") == 2


async def test_http_preview_is_fixed_to_the_head_revision(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    path = "/v1/nexus/voice-drafts/" + draft["id"] + "/previews"
    headers = {"Idempotency-Key": "http-preview-key"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        accepted = await http.post(path, json=_preview_body(), headers=headers)
        assert accepted.status_code == 202, accepted.text
        validate_response(
            "createVoicePreview",
            202,
            {"body": accepted.json(), "headers": dict(accepted.headers)},
        )
        assert accepted.json()["kind"] == "voice_preview"
        assert accepted.json()["status"] == "queued"
        assert accepted.json()["result"] is None
        replay = await http.post(path, json=_preview_body(), headers=headers)
        assert replay.status_code == 202, replay.text
        assert replay.json()["id"] == accepted.json()["id"]
        assert voice_db.count("speech_jobs") == 2

        empty = await http.post(path, json=_preview_body(text=""), headers=headers)
        assert empty.status_code == 400, empty.text
        assert empty.json()["error"]["code"] == "voice_draft_invalid_request"
        assert empty.headers["cache-control"] == "no-store"
        too_long = await http.post(
            path, json=_preview_body(text="x" * 2001), headers={"Idempotency-Key": "preview-long"}
        )
        assert too_long.status_code == 400, too_long.text
        mismatch = await http.post(
            path,
            json={**_preview_body(), "model": "other-model"},
            headers={"Idempotency-Key": "preview-mismatch"},
        )
        assert mismatch.status_code == 422, mismatch.text
        assert mismatch.json()["error"]["code"] == "voice_draft_input_unavailable"
        unknown = await http.post(
            "/v1/nexus/voice-drafts/draft-missing/previews",
            json=_preview_body(),
            headers={"Idempotency-Key": "preview-unknown"},
        )
        assert unknown.status_code == 404, unknown.text
        assert unknown.json()["error"]["code"] == "voice_draft_not_found"

        provider.generate(
            draft["id"],
            _generation_body(draft),
            request_id="request-preview-http-next",
            idempotency_key="preview-http-next-key",
        )
        stale = await http.post(
            path, json=_preview_body(), headers={"Idempotency-Key": "preview-stale"}
        )
        assert stale.status_code == 409, stale.text
        assert stale.json()["error"]["code"] == "voice_draft_conflict"


async def test_http_preview_of_a_clone_keeps_the_clone_task_and_input(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db, "clone")
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    path = "/v1/nexus/voice-drafts/" + draft["id"] + "/previews"
    body = _preview_body(text="Clone preview")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        accepted = await http.post(
            path, json=body, headers={"Idempotency-Key": "clone-preview-key"}
        )
        assert accepted.status_code == 202, accepted.text
        validate_response(
            "createVoicePreview",
            202,
            {"body": accepted.json(), "headers": dict(accepted.headers)},
        )
        assert accepted.json()["kind"] == "voice_preview"
        assert accepted.json()["status"] == "queued"
    document = json.loads(
        voice_db.query(
            "SELECT a.request_document FROM speech_jobs AS j "
            "JOIN admission_operations AS a ON a.operation_id = j.job_id "
            "WHERE j.job_id=%s",
            (accepted.json()["id"],),
        )[0]["request_document"]
    )
    assert document["kind"] == "voice_preview"
    assert document["input"] == {
        "voice_draft_id": draft["id"],
        "draft_revision": "1",
        "text": "Clone preview",
    }
    assert document["model"] == "voice-model"
    assert document["model_binding"] == {"id": "voice-model", "revision": "1"}
    assert voice_db.count("speech_jobs") == 2


async def test_succeeded_preview_projects_the_singular_artifact(
    voice_db: JobSandbox,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    path = "/v1/nexus/voice-drafts/" + draft["id"] + "/previews"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        accepted = await http.post(
            path, json=_preview_body(), headers={"Idempotency-Key": "preview-projection"}
        )
        assert accepted.status_code == 202, accepted.text
    job_id = accepted.json()["id"]
    _seed_preview_artifact(
        voice_db,
        "preview-result",
        receipt="receipt-preview-result",
    )
    voice_db.jobs.advance(job_id, "running")
    voice_db.jobs.advance(
        job_id,
        "succeeded",
        result_json=json.dumps(
            {
                "kind": "voice_preview",
                "voice_draft_id": draft["id"],
                "draft_revision": "1",
                "preview_artifact_id": "preview-result",
                "receipt_id": "receipt-preview-result",
            }
        ),
    )
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        read = await http.get("/v1/nexus/jobs/" + job_id)
        assert read.status_code == 200, read.text
        assert [item["artifact_id"] for item in read.json()["artifacts"]] == ["preview-result"]
        assert read.json()["result"]["preview_artifact_id"] == "preview-result"
        listed = await http.get("/v1/nexus/jobs", params={"kind": "voice_preview"})
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()["data"]] == [job_id]


@pytest.mark.parametrize(
    ("result_artifact", "seed_state", "seed_receipt", "seed_artifact"),
    [
        ("preview-result", "ready", "receipt-preview-result", False),
        ("preview-result", "expired", "receipt-preview-result", True),
        ("preview-result", "ready", "receipt-other", True),
    ],
)
async def test_preview_readback_requires_a_matching_ready_artifact(
    voice_db: JobSandbox,
    result_artifact: str,
    seed_state: str,
    seed_receipt: str,
    seed_artifact: bool,
) -> None:
    provider, draft = _candidate_draft(voice_db)
    job = provider.preview(
        draft["id"],
        _preview_body(),
        request_id="request-preview-readback",
        idempotency_key=None,
    )
    if seed_artifact:
        _seed_preview_artifact(voice_db, result_artifact, receipt=seed_receipt, state=seed_state)
    voice_db.jobs.advance(job.job_id, "running")
    voice_db.jobs.advance(
        job.job_id,
        "succeeded",
        result_json=json.dumps(
            {
                "kind": "voice_preview",
                "voice_draft_id": draft["id"],
                "draft_revision": "1",
                "preview_artifact_id": result_artifact,
                "receipt_id": "receipt-preview-result",
            }
        ),
    )
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        read = await http.get("/v1/nexus/jobs/" + job.job_id)
        assert read.status_code == 503, read.text
        assert read.json()["error"]["code"] == "job_unavailable"
        listed = await http.get("/v1/nexus/jobs", params={"kind": "voice_preview"})
        assert listed.status_code == 503, listed.text


def test_preview_target_is_relocked_before_insert(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create
    captured: dict[str, NewPublicJob] = {}

    def capture(job: NewPublicJob) -> Any:
        captured.setdefault("job", job)
        return original(job)

    monkeypatch.setattr(store, "create", capture)
    provider.preview(
        draft["id"],
        _preview_body(),
        request_id="request-store-preview-1",
        idempotency_key=None,
    )
    monkeypatch.setattr(store, "create", original)
    provider.generate(
        draft["id"],
        _generation_body(draft),
        request_id="request-store-preview-next",
        idempotency_key=None,
    )
    probe = replace(captured["job"], job_id="job-stale-preview-probe")
    result = original(probe)
    assert result.outcome == "rejected"
    assert result.error_code == "stale"
    assert voice_db.count("speech_jobs") == 3


def _assert_conflict_envelope(response: Any, operation: str) -> dict[str, Any]:
    """A real 409 envelope, not a bare status: stable code and no-retry headers."""
    assert response.status_code == 409, response.text
    body = response.json()
    error = body["error"]
    assert error["code"] == "voice_draft_conflict"
    assert error["type"] == "invalid_request_error"
    assert error["retryable"] is False
    assert error["param"] is None
    assert error["request_id"]
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Should-Retry"] == "false"
    # A bare framework status would carry no envelope; ``Allow`` belongs to a
    # 405, so a 409 must not masquerade as the method-not-allowed reply.
    assert "Allow" not in response.headers
    validate_response(
        operation,
        409,
        {"body": body, "headers": dict(response.headers)},
    )
    return cast(dict[str, Any], body)


def _assert_generic_unavailable_envelope(response: Any) -> None:
    """The generic Job surface keeps its non-retryable 503 for the same result."""
    assert response.status_code == 503, response.text
    body = response.json()
    error = body["error"]
    assert error["code"] == "job_unavailable"
    assert error["type"] == "service_unavailable_error"
    assert error["retryable"] is False
    assert response.headers["Cache-Control"] == "no-store"
    assert "X-Should-Retry" not in response.headers
    parse_contract("ErrorResponse", body)


def _assert_contract_violation_envelope(response: Any, operation: str) -> None:
    """A deterministic refusal is a 500 implementation defect, never a conflict."""
    assert response.status_code == 500, response.text
    body = response.json()
    error = body["error"]
    assert error["code"] == "voice_draft_contract_violation"
    assert error["type"] == "api_error"
    assert error["retryable"] is False
    assert error["param"] is None
    assert error["request_id"]
    assert response.headers["Content-Type"] == "application/json"
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Should-Retry"] == "false"
    validate_response(
        operation,
        500,
        {"body": body, "headers": dict(response.headers)},
    )


@pytest.mark.parametrize(
    ("kind", "operation", "path"),
    [
        ("design", "createVoiceDesign", "/v1/nexus/voice-designs"),
        ("clone", "createVoiceClone", "/v1/nexus/voice-clones"),
    ],
)
async def test_create_insert_fact_change_is_a_conflict_not_a_retryable_503(
    voice_db: JobSandbox,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    operation: str,
    path: str,
) -> None:
    store = voice_db.jobs._store
    original = store.create

    def retire_binding(job: NewPublicJob) -> Any:
        # Prepare already pinned the published revision; the selected head
        # disappears before the insertion transaction reads it again.
        voice_db.admin.execute(
            "DELETE FROM speech_publication_heads "
            "WHERE kind = 'binding' AND object_id = 'voice-model'"
        )
        return original(job)

    monkeypatch.setattr(store, "create", retire_binding)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=_provider(voice_db))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(path, json=_body(kind))
    _assert_conflict_envelope(response, operation)
    # Nothing committed: the draft and its Job both rolled back.
    assert voice_db.count("speech_jobs") == 0
    assert voice_db.count("speech_voice_drafts") == 0


async def test_generate_insert_fact_change_is_a_conflict_not_a_retryable_503(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create_revision

    def retire_binding(job: NewPublicJob, *, draft_id: str, expected_revision: str) -> Any:
        voice_db.admin.execute(
            "DELETE FROM speech_publication_heads "
            "WHERE kind = 'binding' AND object_id = 'voice-model'"
        )
        return original(job, draft_id=draft_id, expected_revision=expected_revision)

    monkeypatch.setattr(store, "create_revision", retire_binding)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/generations",
            json=_generation_body(draft),
        )
    _assert_conflict_envelope(response, "generateVoiceDraftRevision")
    assert voice_db.count("speech_jobs") == 1
    assert voice_db.count("speech_voice_draft_revisions") == 1


async def test_validate_insert_fact_change_is_a_conflict_not_a_retryable_503(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create

    def expire_candidate(job: NewPublicJob) -> Any:
        # The preview was ready during prepare; the locked re-read in
        # _lock_validation_target must reject the now-stale evidence.
        voice_db.admin.execute(
            "UPDATE speech_artifacts SET artifact_state = 'expired' "
            "WHERE artifact_id = 'preview-synthetic'"
        )
        return original(job)

    monkeypatch.setattr(store, "create", expire_candidate)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
    _assert_conflict_envelope(response, "validateVoiceDraftRevision")
    assert voice_db.count("speech_jobs") == 1


def test_public_job_validation_target_waits_for_a_concurrent_publication(
    voice_db: JobSandbox,
) -> None:
    """A validation Job is admitted only against a still-generatable head.

    ``_lock_validation_target`` takes the ``speech_voice_drafts`` row and then
    re-reads, in one statement, the head revision, the draft status, the
    generation Job's state and result and every preview Artifact that result
    names. The invariant: a ``voice_validation`` Job may only target the
    current head revision of a draft that is still a candidate, and none of
    those facts may come from a snapshot taken before the lock.

    Here the draft is published by a transaction that is still open while the
    create runs, so the draft row is the only resource the two share. The
    create must wait for that transaction (observed in ``pg_blocking_pids``)
    and then answer draft_not_generatable from the committed status, instead of
    inserting the Job its earlier, pre-publication reads would have allowed.
    """
    provider, draft = _candidate_draft(voice_db)
    before = voice_db.count("speech_jobs")
    locked = threading.Event()
    observed = threading.Event()
    publisher_errors: list[BaseException] = []

    def publish() -> None:
        try:
            with portable_pg_connect(voice_db.url, row_factory=dict_row) as connection:
                connection.execute(f'SET search_path TO "{voice_db.schema}", pg_catalog')
                connection.execute(
                    "UPDATE speech_voice_drafts SET status = 'published' WHERE draft_id = %s",
                    (draft["id"],),
                )
                locked.set()
                pid = connection.info.backend_pid
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    row = connection.execute(
                        "SELECT count(*) AS waiting FROM pg_stat_activity "
                        "WHERE pid <> %s AND %s = ANY(pg_blocking_pids(pid))",
                        (pid, pid),
                    ).fetchone()
                    assert row is not None
                    if int(row["waiting"]):
                        observed.set()
                        return
                    time.sleep(0.01)
                raise AssertionError("No concurrent PostgreSQL lock wait observed")
        except BaseException as exc:
            publisher_errors.append(exc)
            raise
        finally:
            locked.set()

    publisher = threading.Thread(target=publish, name="publication-holder")
    publisher.start()
    try:
        assert locked.wait(timeout=5), "Publication transaction did not lock the draft row in time"
        if publisher_errors:
            raise publisher_errors[0]
        with pytest.raises(VoiceDraftNotGeneratableError):
            provider.validate(
                draft["id"],
                {"expected_draft_revision": "1", "validation_set_revision": "1"},
                request_id="req-validate-race",
                idempotency_key=None,
            )
    finally:
        publisher.join(timeout=10)
    assert not publisher.is_alive()
    if publisher_errors:
        raise publisher_errors[0]
    assert observed.is_set()
    assert voice_db.count("speech_jobs") == before


async def test_deterministic_insert_rejection_is_a_500_contract_violation(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create

    def reject_insert(job: NewPublicJob) -> Any:
        # A deterministic database refusal (CHECK violation) is an
        # implementation defect, not a client conflict or a retryable outage.
        voice_db.admin.execute(
            "ALTER TABLE speech_jobs ADD CONSTRAINT synthetic_preview_rejection "
            "CHECK (false) NOT VALID"
        )
        try:
            return original(job)
        finally:
            voice_db.admin.execute(
                "ALTER TABLE speech_jobs DROP CONSTRAINT synthetic_preview_rejection"
            )

    monkeypatch.setattr(store, "create", reject_insert)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/previews",
            json=_preview_body(),
        )
    _assert_contract_violation_envelope(response, "createVoicePreview")
    assert voice_db.count("speech_jobs") == 1


async def test_revision_storage_rejection_is_a_500_contract_violation(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create_revision

    def reject_revision(job: NewPublicJob, *, draft_id: str, expected_revision: str) -> Any:
        # A deterministic revision-table refusal is an implementation defect,
        # not a client conflict or a retryable submission outage.
        voice_db.admin.execute(
            "ALTER TABLE speech_voice_draft_revisions "
            "ADD CONSTRAINT synthetic_revision_rejection CHECK (false) NOT VALID"
        )
        try:
            return original(job, draft_id=draft_id, expected_revision=expected_revision)
        finally:
            voice_db.admin.execute(
                "ALTER TABLE speech_voice_draft_revisions "
                "DROP CONSTRAINT synthetic_revision_rejection"
            )

    monkeypatch.setattr(store, "create_revision", reject_revision)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/" + draft["id"] + "/generations",
            json=_generation_body(draft),
        )
    _assert_contract_violation_envelope(response, "generateVoiceDraftRevision")
    assert voice_db.count("speech_jobs") == 1
    assert voice_db.count("speech_voice_draft_revisions") == 1


async def test_pool_exhaustion_in_the_submission_window_is_outcome_unknown(
    voice_db: JobSandbox,
) -> None:
    """A connection failure at insert cannot prove the transaction rolled back."""
    exhausted = speech_pool(
        voice_db.url,
        schema=voice_db.schema,
        max_size=1,
        max_waiting=1,
        name="voice-drafts-pool-exhaustion",
    )
    with exhausted:
        store = PostgresPublicJobs(exhausted, timeout_seconds=0.2)
        jobs = PublicJobs(voice_db.jobs._facts, store)
        provider = VoiceDrafts(jobs, PostgresVoiceDrafts(voice_db.pool))
        app = create_app(settings=_settings(), jobs=jobs, voice_drafts=provider)
        with exhausted.connection():
            async with AsyncClient(
                transport=ASGITransport(app), base_url="http://localhost"
            ) as http:
                unkeyed = await http.post("/v1/nexus/voice-designs", json=_body("design"))
                keyed = await http.post(
                    "/v1/nexus/voice-designs",
                    json=_body("design"),
                    headers={"Idempotency-Key": "pool-exhaustion-key"},
                )
    assert unkeyed.status_code == 409, unkeyed.text
    assert unkeyed.json()["error"]["code"] == "voice_draft_outcome_unknown"
    assert unkeyed.json()["error"]["retryable"] is False
    assert unkeyed.headers["X-Should-Retry"] == "false"
    validate_response(
        "createVoiceDesign", 409, {"body": unkeyed.json(), "headers": dict(unkeyed.headers)}
    )
    assert keyed.status_code == 503, keyed.text
    assert keyed.json()["error"]["code"] == "voice_draft_outcome_unknown"
    assert keyed.json()["error"]["retryable"] is True
    assert keyed.headers["X-Should-Retry"] == "true"
    validate_response(
        "createVoiceDesign", 503, {"body": keyed.json(), "headers": dict(keyed.headers)}
    )
    assert voice_db.count("speech_jobs") == 0
    assert voice_db.count("speech_voice_drafts") == 0


async def test_generic_validation_same_fact_change_stays_unretryable_503(
    voice_db: JobSandbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider, draft = _candidate_draft(voice_db)
    store = voice_db.jobs._store
    original = store.create

    def expire_candidate(job: NewPublicJob) -> Any:
        voice_db.admin.execute(
            "UPDATE speech_artifacts SET artifact_state = 'expired' "
            "WHERE artifact_id = 'preview-synthetic'"
        )
        return original(job)

    monkeypatch.setattr(store, "create", expire_candidate)
    app = create_app(settings=_settings(), jobs=voice_db.jobs, voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/jobs",
            json={
                "kind": "voice_validation",
                "input": {
                    "voice_draft_id": draft["id"],
                    "draft_revision": "1",
                    "validation_set_revision": "1",
                },
            },
        )
    _assert_generic_unavailable_envelope(response)
    assert voice_db.count("speech_jobs") == 1
