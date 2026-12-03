"""The production API assembly admits only the configured dispatch lanes."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from speechnexus_contracts import parse

from speechnexus_backend import job_runtime
from speechnexus_backend.app import create_app
from speechnexus_backend.speech.application.public_jobs import (
    BindingFact,
    JobKindNotDispatchableError,
    PublicJobs,
    WorkspaceFact,
)
from speechnexus_backend.speech.infrastructure.deletion_executions_postgres import (
    PostgresDeletionExecutions,
)
from speechnexus_backend.speech.infrastructure.deletion_plans_postgres import PostgresDeletionPlans
from tests.unit.backend.test_health import _settings
from tests.unit.backend.test_public_job_event_stream import RetryStore
from tests.unit.backend.test_public_jobs import Facts, _body
from tests.unit.backend.test_voice_creation_jobs import INPUTS, RecordingStore, VoiceFacts

KINDS_ENV = "SPEECHNEXUS_JOB_DISPATCH_KINDS"
JOBS = "/v1/nexus/jobs"
ASR = {"kind": "asr", "model": "tts-quality", "input": {"audio_asset_id": "audio-test"}}


@pytest.fixture(autouse=True)
def isolate_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)


class JobAdapter(Facts, RetryStore):
    def __init__(self) -> None:
        Facts.__init__(self)
        RetryStore.__init__(self)
        self.binding = BindingFact(self.binding.publication, {"tasks": ["asr_file", "tts_file"]})
        self.workspace_reads = 0

    def workspace(self, workspace_id: str) -> WorkspaceFact | None:
        self.workspace_reads += 1
        return super().workspace(workspace_id)

    def asset(self, workspace_id: str, asset_id: str) -> tuple[str, str] | None:
        return ("ready", "asr_input") if asset_id == "audio-test" else None


@asynccontextmanager
async def _client(
    monkeypatch: pytest.MonkeyPatch, adapter: JobAdapter, kinds: str | None
) -> AsyncIterator[AsyncClient]:
    with monkeypatch.context() as env:
        env.setenv("SPEECHNEXUS_JOB_WRITER_DATABASE_URL", "postgresql://unused@127.0.0.1/unused")
        if kinds is None:
            env.delenv(KINDS_ENV, raising=False)
        else:
            env.setenv(KINDS_ENV, kinds)
        env.setattr(job_runtime, "speech_pool", MagicMock())
        env.setattr(job_runtime, "require_migrated_schema", MagicMock())
        env.setattr(job_runtime, "_verify_privileges", MagicMock())
        env.setattr(
            job_runtime, "_database_identity", MagicMock(return_value=("unused", "local", 0))
        )
        env.setattr(job_runtime, "PostgresPublicJobs", MagicMock(return_value=adapter))
        env.setattr(PostgresDeletionPlans, "missing_privileges", lambda self: ())
        env.setattr(PostgresDeletionExecutions, "missing_privileges", lambda self: ())
        app = create_app(settings=_settings())
        async with (
            app.router.lifespan_context(app),
            AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
        ):
            yield client


async def test_asr_only_refuses_tts_before_preparing_or_writing_a_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = JobAdapter()
    async with _client(monkeypatch, adapter, "asr") as client:
        for headers in ({}, {"Idempotency-Key": "new-tts-key"}):
            response = await client.post(JOBS, json=_body(), headers=headers)
            assert response.status_code == 422, response.text
            assert response.json()["error"]["code"] == "job_kind_not_dispatchable"
            assert response.json()["error"]["retryable"] is False
        assert adapter.workspace_reads == 0
        assert adapter.requests == [] and adapter.jobs == {} and adapter.documents == {}
        response = await client.post(JOBS, json=ASR)
    assert response.status_code == 202, response.text
    assert [request.kind for request in adapter.requests] == ["asr"]


@pytest.mark.parametrize("kinds", [None, "", " asr , tts "])
async def test_tts_reaches_admission_when_enabled_or_legacy(
    monkeypatch: pytest.MonkeyPatch, kinds: str | None
) -> None:
    adapter = JobAdapter()
    async with _client(monkeypatch, adapter, kinds) as client:
        response = await client.post(JOBS, json=_body())
    assert response.status_code == 202, response.text
    assert [request.kind for request in adapter.requests] == ["tts"]


async def test_withdrawn_lane_preserves_keyed_replay_but_refuses_new_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = JobAdapter()
    previous = PublicJobs(adapter, adapter)
    parent = previous.submit(
        parse("JobCreateRequest", _body()), request_id="req-parent", idempotency_key="old-tts-key"
    )
    previous.advance(parent.job_id, "failed", error_code="engine_failure")
    replacement = previous.retry(
        parent.job_id, request_id="req-retry", idempotency_key="old-retry-key"
    )
    original_reads = adapter.workspace_reads
    async with _client(monkeypatch, adapter, "asr") as client:
        original = await client.get(f"{JOBS}/{parent.job_id}")
        assert original.status_code == 200, original.text
        assert original.json()["id"] == parent.job_id
        response = await client.post(JOBS, json=_body(), headers={"Idempotency-Key": "old-tts-key"})
        assert response.status_code == 202, response.text
        assert response.json()["id"] == parent.job_id
        conflict = await client.post(
            JOBS,
            json=_body(input={"text": "different"}),
            headers={"Idempotency-Key": "old-tts-key"},
        )
        assert conflict.status_code == 409, conflict.text
        retry = f"{JOBS}/{parent.job_id}/retries"
        response = await client.post(retry, headers={"Idempotency-Key": "old-retry-key"})
        assert response.status_code == 202, response.text
        assert response.json()["id"] == replacement.job_id
        response = await client.post(retry, headers={"Idempotency-Key": "new-retry-key"})
        assert response.status_code == 409, response.text
        assert response.json()["error"]["code"] == "job_retry_not_allowed"
    assert adapter.workspace_reads == original_reads
    assert [request.job_id for request in adapter.requests] == [parent.job_id, replacement.job_id]


def test_deployment_refuses_a_revision_append_before_advancing_the_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Isolate the deployment guard from the release-wide refusal of generations.
    monkeypatch.setattr(
        "speechnexus_backend.speech.application.public_jobs.UNDISPATCHABLE_JOB_KINDS", ()
    )
    store = RecordingStore()
    service = PublicJobs(VoiceFacts(), store, dispatch_kinds=("asr",))
    payload = {
        "kind": "voice_design",
        "model": "tts-quality",
        "workspace_id": "workspace-default",
        "input": INPUTS["voice_design"],
        "draft_target": {"id": "draft-abc", "expected_revision": "1"},
    }
    with pytest.raises(JobKindNotDispatchableError, match="voice_design"):
        service.submit_revision(
            payload,
            draft_id="draft-abc",
            expected_revision="1",
            request_id="req-revision",
            idempotency_key="new-revision-key",
        )
    assert store.revisions == 0 and store.requests == []


@pytest.mark.parametrize("kinds", ["asr,asr", "asr,unknown", ", "])
def test_api_rejects_invalid_dispatch_selection(
    monkeypatch: pytest.MonkeyPatch, kinds: str
) -> None:
    monkeypatch.setenv(KINDS_ENV, kinds)
    with pytest.raises(ValidationError, match="Dispatch lane Job kind"):
        _settings()
