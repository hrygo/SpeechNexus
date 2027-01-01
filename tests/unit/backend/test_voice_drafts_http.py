"""Generated wire validation and actual voice router over synthetic Job facts."""

import json
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from speechnexus_contracts.voice_drafts_http import validate_response

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.speech.application.public_jobs import (
    JobAdmissionRejectedError,
    JobOutcomeUnknownError,
    JobRejectedError,
    PublicJobs,
)
from speechnexus_backend.speech.application.voice_drafts import (
    VoiceDrafts,
    voice_input_document,
)
from speechnexus_backend.speech.domain.public_jobs import (
    JobArtifactFact,
    JobCreateResult,
    JobState,
    NewPublicJob,
    RevisionCreateResult,
)
from speechnexus_backend.speech.infrastructure.voice_drafts_postgres import _view
from tests.support.voice_recipe import plan_a_write_path  # noqa: F401
from tests.unit.backend.test_health import _settings
from tests.unit.backend.test_public_jobs import NOW, Store
from tests.unit.backend.test_voice_creation_jobs import VoiceFacts


class ArtifactStore(Store):
    """A fake Job store that can also answer committed preview facts."""

    def __init__(self) -> None:
        super().__init__()
        self.artifacts: dict[str, JobArtifactFact] = {}
        self.not_ready: set[str] = set()

    def artifact(self, workspace_id: str, artifact_id: str) -> JobArtifactFact | None:
        if artifact_id in self.not_ready:
            return None
        return self.artifacts.get(artifact_id)


class LostAckStore(ArtifactStore):
    """Commit the real fake Job, then drop the acknowledgement exactly once."""

    def __init__(self) -> None:
        super().__init__()
        self.lose_next = True

    def create(self, job: NewPublicJob) -> JobCreateResult:
        result = super().create(job)
        if self.lose_next and result.outcome == "created":
            self.lose_next = False
            return JobCreateResult("unknown", error_code="outcome_unknown")
        return result


class DraftStore:
    def __init__(self, jobs_store: ArtifactStore | None = None) -> None:
        self.jobs_store = jobs_store if jobs_store is not None else ArtifactStore()
        self.jobs, self.requests = self.jobs_store.jobs, self.jobs_store.requests

    def draft_exists(self, draft_id: str) -> bool:
        return draft_id.removeprefix("draft-") in self.jobs

    def revision(self, draft_id: str, revision: str) -> dict[str, Any] | None:
        view = self.get(draft_id)
        if view is None or revision != view["revision"]["revision"]:
            return None
        return cast(dict[str, Any], view["revision"])

    def revision_target(self, draft_id: str, revision: str) -> dict[str, Any] | None:
        view = self.get(draft_id)
        if view is None or revision != view["revision"]["revision"]:
            return None
        return {
            "kind": view["draft"]["kind"],
            "status": view["draft"]["status"],
            "head_revision": view["draft"]["head_revision"],
            "workspace_id": "workspace-default",
            "binding": {"id": "tts-quality", "revision": "2"},
        }

    def get(self, draft_id: str, revision: str | None = None) -> dict[str, Any] | None:
        job = self.jobs.get(draft_id.removeprefix("draft-"))
        if job is None or (revision is not None and revision != "1"):
            return None
        request = next(item for item in self.requests if item.job_id == job.job_id)
        kind = job.kind.removeprefix("voice_")
        return _view(
            {
                "draft_id": draft_id,
                "generation_job_id": job.job_id,
                "kind": kind,
                "status": "generating",
                "head_revision": "1",
                "metadata_revision": 1,
                "display_name": "Voice " + kind,
                "input_json": voice_input_document(
                    json.loads(request.request_document)["input"], kind
                ),
                "binding_json": '{"id":"tts-quality","revision":"2"}',
                "created_at_us": NOW,
                "updated_at_us": NOW,
                "job_updated_at_us": NOW,
                "job_state": job.state,
                "result_json": job.result_json,
                "error_code": job.error_code,
            }
        )

    def update_metadata(
        self, draft_id: str, command: Any, idempotency_key: str | None
    ) -> dict[str, Any]:
        raise AssertionError("Invalid HTTP metadata must never reach the write port")


def _service() -> tuple[VoiceDrafts, DraftStore]:
    store = DraftStore()
    return VoiceDrafts(PublicJobs(VoiceFacts(), store.jobs_store), store), store


def _provider(store: DraftStore) -> tuple[VoiceDrafts, PublicJobs]:
    jobs = PublicJobs(VoiceFacts(), store.jobs_store)
    return VoiceDrafts(jobs, store), jobs


@pytest.mark.parametrize("kind", ["design", "clone"])
async def test_create_and_read_validate_against_generated_surface(kind: str) -> None:
    provider, store = _service()
    app = create_app(settings=_settings(), voice_drafts=provider)
    payload = {
        "model": "tts-quality",
        "input": (
            {"description": "Synthetic warm voice", "preview_text": "Synthetic preview"}
            if kind == "design"
            else {"reference_audio_asset_id": "synthetic-reference", "source_use_confirmed": True}
        ),
    }
    path = "/v1/nexus/voice-" + ("designs" if kind == "design" else "clones")
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        first = await http.post(path, json=payload, headers={"Idempotency-Key": "test-voice-key"})
        assert first.status_code == 202, first.text
        validate_response(
            "createVoiceDesign" if kind == "design" else "createVoiceClone",
            202,
            {"body": first.json(), "headers": dict(first.headers)},
        )
        replay = await http.post(path, json=payload, headers={"Idempotency-Key": "test-voice-key"})
        assert replay.json() == first.json()
        assert len(store.requests) == 1
        read = await http.get("/v1/nexus/voice-drafts/" + first.json()["draft"]["id"])
        assert read.status_code == 200, read.text
        validate_response("getVoiceDraft", 200, {"body": read.json()})
        assert read.json()["revision"]["input"]["kind"] == kind


@pytest.mark.parametrize(
    "body",
    [
        {"model": "tts-quality", "input": {}},
        {
            "model": "tts-quality",
            "input": {
                "reference_audio_asset_id": "synthetic-reference",
                "source_use_confirmed": False,
            },
        },
        {
            "model": "tts-quality",
            "input": {
                "reference_audio_asset_id": "synthetic-reference",
                "source_use_confirmed": True,
            },
            "status": "published",
        },
    ],
)
async def test_invalid_clone_is_400_without_submission(body: dict[str, Any]) -> None:
    provider, store = _service()
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.post("/v1/nexus/voice-clones", json=body)
    assert response.status_code == 400
    assert not store.requests


async def test_metadata_status_rejected_and_missing_draft_distinguished() -> None:
    provider, _ = _service()
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        path = "/v1/nexus/voice-drafts/missing-draft"
        response = await http.patch(
            path,
            json={
                "expected_metadata_revision": 1,
                "display_name": "Synthetic",
                "status": "published",
            },
        )
        assert response.status_code == 422
        assert (await http.get(path)).status_code == 404
        for headers in ({"Host": "evil.example"}, {"Origin": "https://evil.example"}):
            assert (await http.get(path, headers=headers)).status_code == 403
        assert (await http.get(path + "?unknown=1")).status_code == 400
        assert (
            await http.post(
                "/v1/nexus/voice-designs",
                content=b'{"model":NaN}',
                headers={"Content-Type": "application/json"},
            )
        ).status_code == 400


async def test_voice_provider_absence_is_a_real_unavailable_error() -> None:
    app = create_app(settings=_settings())
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.get("/v1/nexus/voice-drafts/missing-draft")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "voice_draft_unavailable"
    # A refused storage read is not a permission to repeat the same dispatch; the
    # value matches the Job surface's `job_unavailable` (#828 review M5).
    assert response.json()["error"]["retryable"] is False
    validate_response(
        "getVoiceDraft", 503, {"body": response.json(), "headers": dict(response.headers)}
    )


@pytest.mark.parametrize("state", ["failed", "cancelled", "expired"])
async def test_terminal_generation_projects_a_named_failure(state: str) -> None:
    store = DraftStore()
    jobs = PublicJobs(VoiceFacts(), store.jobs_store)
    provider = VoiceDrafts(jobs, store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        assert created.status_code == 202, created.text
        draft_id = created.json()["draft"]["id"]
        job_id = created.json()["job"]["id"]
        # pending may expire directly; failed and cancelled are reached while running.
        if state != "expired":
            jobs.advance(job_id, "running")
        jobs.advance(
            job_id,
            cast(JobState, state),
            error_code="synthetic_generation_failure" if state == "failed" else None,
        )
        read = await http.get("/v1/nexus/voice-drafts/" + draft_id)
    assert read.status_code == 200, read.text
    body = read.json()
    assert body["draft"]["status"] == "failed"
    failure = body["revision"]["failure"]
    assert failure["code"] == (
        "synthetic_generation_failure" if state == "failed" else "voice_generation_" + state
    )
    assert failure["retryable"] is False
    validate_response("getVoiceDraft", 200, {"body": body})


@pytest.mark.parametrize("language", ["", "   ", "x" * 36])
async def test_blank_or_overlong_language_is_rejected_before_submission(language: str) -> None:
    provider, store = _service()
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {
                    "description": "Synthetic voice",
                    "preview_text": "Synthetic preview",
                    "language": language,
                },
            },
        )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "voice_draft_invalid_request"
    assert not store.requests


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
async def test_language_accepts_any_contract_string(language: str, expected: str) -> None:
    provider, store = _service()
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {
                    "description": "Synthetic voice",
                    "preview_text": "Synthetic preview",
                    "language": language,
                },
            },
        )
    assert response.status_code == 202, response.text
    assert len(store.requests) == 1
    draft_id = response.json()["draft"]["id"]
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        read = await http.get("/v1/nexus/voice-drafts/" + draft_id)
    assert read.status_code == 200, read.text
    assert read.json()["revision"]["input"]["language"] == expected


async def test_draft_revision_selects_an_exact_revision() -> None:
    provider, _store = _service()
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        path = "/v1/nexus/voice-drafts/" + created.json()["draft"]["id"]
        omitted = await http.get(path)
        head = await http.get(path, params={"draft_revision": "1"})
        missing = await http.get(path, params={"draft_revision": "2"})
    assert omitted.status_code == 200, omitted.text
    assert omitted.json()["revision"]["revision"] == "1"
    assert head.status_code == 200, head.text
    assert head.json()["revision"]["revision"] == "1"
    # rev2 does not exist in this slice; it must be 404, never a relabelled rev1.
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "voice_draft_not_found"


def _candidate_result(
    draft_id: str,
    *,
    receipt: str | None = "receipt-candidate",
    previews: list[str] | None = None,
) -> str:
    result: dict[str, Any] = {
        "kind": "voice_design",
        "voice_draft_id": draft_id,
        "draft_revision": "1",
        "preview_artifact_ids": ["preview-synthetic"] if previews is None else previews,
    }
    if receipt is not None:
        result["receipt_id"] = receipt
    return json.dumps(result)


def _preview(
    artifact_id: str = "preview-synthetic", *, receipt: str = "receipt-candidate"
) -> JobArtifactFact:
    return JobArtifactFact(
        artifact_id,
        "preview",
        "audio/wav",
        128,
        "sha256:" + "c" * 64,
        receipt,
    )


async def test_candidate_requires_a_matching_receipt_and_ready_preview() -> None:
    store = DraftStore()
    provider, jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        assert created.status_code == 202, created.text
        draft_id, job_id = created.json()["draft"]["id"], created.json()["job"]["id"]
        jobs.advance(job_id, "running")
        jobs.advance(
            job_id,
            "succeeded",
            result_json=_candidate_result(draft_id),
        )
        store.jobs_store.artifacts["preview-synthetic"] = _preview()
        read = await http.get("/v1/nexus/voice-drafts/" + draft_id)
    assert read.status_code == 200, read.text
    assert read.json()["revision"]["status"] == "candidate"
    assert read.json()["revision"]["preview_artifact_ids"] == ["preview-synthetic"]
    validate_response("getVoiceDraft", 200, {"body": read.json()})


@pytest.mark.parametrize(
    ("mode", "result", "artifacts", "not_ready"),
    [
        ("missing-receipt", _candidate_result("PLACEHOLDER", receipt=None), [_preview()], set()),
        ("missing-artifact", _candidate_result("PLACEHOLDER"), [], set()),
        (
            "wrong-receipt",
            _candidate_result("PLACEHOLDER"),
            [_preview(receipt="receipt-other")],
            set(),
        ),
        (
            "not-ready",
            _candidate_result("PLACEHOLDER"),
            [_preview()],
            {"preview-synthetic"},
        ),
    ],
)
async def test_candidate_keeps_only_committed_ready_preview_artifacts(
    mode: str,
    result: str,
    artifacts: list[JobArtifactFact],
    not_ready: set[str],
) -> None:
    store = DraftStore()
    provider, jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        assert created.status_code == 202, created.text
        draft_id, job_id = created.json()["draft"]["id"], created.json()["job"]["id"]
        jobs.advance(job_id, "running")
        jobs.advance(job_id, "succeeded", result_json=result.replace("PLACEHOLDER", draft_id))
        for fact in artifacts:
            store.jobs_store.artifacts[fact.artifact_id] = fact
        store.jobs_store.not_ready = not_ready
        read = await http.get("/v1/nexus/voice-drafts/" + draft_id)
    assert read.status_code == 503, (mode, read.text)
    assert read.json()["error"]["code"] == "voice_draft_unavailable"
    # A refused storage read is not a permission to repeat the same dispatch; the
    # value matches the Job surface's `job_unavailable` (#828 review M5).
    assert read.json()["error"]["retryable"] is False
    validate_response("getVoiceDraft", 503, {"body": read.json(), "headers": dict(read.headers)})


async def test_lost_create_ack_with_a_key_replays_the_original_draft() -> None:
    store = DraftStore(LostAckStore())
    provider, _jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    body = {
        "model": "tts-quality",
        "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
    }
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        lost = await http.post(
            "/v1/nexus/voice-designs", json=body, headers={"Idempotency-Key": "lost-ack-key"}
        )
        assert lost.status_code == 503, lost.text
        assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
        assert lost.json()["error"]["retryable"] is True
        assert lost.headers["X-Should-Retry"] == "true"
        validate_response(
            "createVoiceDesign", 503, {"body": lost.json(), "headers": dict(lost.headers)}
        )
        replay = await http.post(
            "/v1/nexus/voice-designs", json=body, headers={"Idempotency-Key": "lost-ack-key"}
        )
        assert replay.status_code == 202, replay.text
        assert len(store.requests) == 1
        assert len(store.jobs_store.jobs) == 1
        different = await http.post(
            "/v1/nexus/voice-designs", json=body, headers={"Idempotency-Key": "another-key"}
        )
        assert different.status_code == 202, different.text
        assert different.json()["draft"]["id"] != replay.json()["draft"]["id"]
        assert len(store.requests) == 2


async def test_lost_create_ack_without_a_key_is_not_a_retryable_503() -> None:
    store = DraftStore(LostAckStore())
    provider, _jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    body = {
        "model": "tts-quality",
        "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        lost = await http.post("/v1/nexus/voice-designs", json=body)
        assert lost.status_code == 409, lost.text
        assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
        assert lost.json()["error"]["retryable"] is False
        assert lost.headers["X-Should-Retry"] == "false"
        validate_response(
            "createVoiceDesign", 409, {"body": lost.json(), "headers": dict(lost.headers)}
        )
        resubmitted = await http.post("/v1/nexus/voice-designs", json=body)
        assert resubmitted.status_code == 202, resubmitted.text
        assert resubmitted.json()["draft"]["id"] != lost.json().get("draft", {}).get("id")
        assert len(store.requests) == 2


async def test_contract_violation_is_a_500_not_a_retryable_503() -> None:
    class BrokenStore(DraftStore):
        def get(self, draft_id: str, revision: str | None = None) -> dict[str, Any] | None:
            # A reply that cannot satisfy VoiceDraftView: the draft has no fields.
            return {"object": "nexus.voice_draft_view", "draft": {}, "revision": None}

    store = BrokenStore()
    provider = VoiceDrafts(PublicJobs(VoiceFacts(), store.jobs_store), store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.get("/v1/nexus/voice-drafts/draft-anything")
    assert response.status_code == 500, response.text
    assert response.json()["error"]["code"] == "voice_draft_contract_violation"
    assert response.json()["error"]["retryable"] is False
    assert response.headers["X-Should-Retry"] == "false"
    validate_response(
        "getVoiceDraft", 500, {"body": response.json(), "headers": dict(response.headers)}
    )


class LostRevisionStore(ArtifactStore):
    def create_revision(self, job: NewPublicJob, *, draft_id: str, expected_revision: str) -> Any:
        raise JobOutcomeUnknownError


class RejectedRevisionStore(ArtifactStore):
    def __init__(self, error_code: str | None = "job_rejected") -> None:
        super().__init__()
        self.error_code = error_code

    def create_revision(self, job: NewPublicJob, *, draft_id: str, expected_revision: str) -> Any:
        return RevisionCreateResult("rejected", error_code=self.error_code)


class MissingJobStore(ArtifactStore):
    def create(self, job: NewPublicJob) -> JobCreateResult:
        # A "created" outcome without a Job cannot describe committed state.
        return JobCreateResult("created", job=None)


class RejectingReadStore(DraftStore):
    def get(self, draft_id: str, revision: str | None = None) -> dict[str, Any] | None:
        raise JobRejectedError("facts_changed")


class RejectingUpdateStore(DraftStore):
    def update_metadata(
        self, draft_id: str, command: Any, idempotency_key: str | None
    ) -> dict[str, Any]:
        raise JobRejectedError("identity_conflict")


@pytest.mark.parametrize(
    ("error_code", "status", "wire", "kind", "retryable"),
    [
        ("job_rejected", 409, "voice_draft_conflict", "invalid_request_error", False),
        ("job_identity_conflict", 409, "voice_draft_conflict", "invalid_request_error", False),
        ("revision_exhausted", 409, "voice_draft_conflict", "invalid_request_error", False),
        ("storage_rejected", 500, "voice_draft_contract_violation", "api_error", False),
        (None, 500, "voice_draft_contract_violation", "api_error", False),
    ],
)
async def test_generate_rejection_reason_maps_to_its_declared_status(
    error_code: str | None, status: int, wire: str, kind: str, retryable: bool
) -> None:
    """Only a storage outage is retryable; defects and conflicts are not."""
    store = DraftStore(RejectedRevisionStore(error_code))
    provider, _jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        assert created.status_code == 202, created.text
        rejected = await http.post(
            "/v1/nexus/voice-drafts/" + created.json()["draft"]["id"] + "/generations",
            json={
                "expected_draft_revision": "1",
                "model": "tts-quality",
                "input": {
                    "description": "Synthetic next voice",
                    "preview_text": "Synthetic next preview",
                },
            },
            headers={"Idempotency-Key": "generate-rejected-key"},
        )
    assert rejected.status_code == status, rejected.text
    body = rejected.json()
    assert body["error"]["code"] == wire
    assert body["error"]["type"] == kind
    assert body["error"]["retryable"] is retryable
    assert rejected.headers["Cache-Control"] == "no-store"
    assert rejected.headers["X-Should-Retry"] == ("true" if retryable else "false")
    validate_response(
        "generateVoiceDraftRevision",
        status,
        {"body": body, "headers": dict(rejected.headers)},
    )


async def test_created_without_a_job_is_a_500_not_a_conflict() -> None:
    """A missing result payload is an implementation defect, never a 409."""
    store = DraftStore(MissingJobStore())
    provider, _jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
    assert response.status_code == 500, response.text
    body = response.json()
    assert body["error"]["code"] == "voice_draft_contract_violation"
    assert body["error"]["type"] == "api_error"
    assert body["error"]["retryable"] is False
    assert response.headers["X-Should-Retry"] == "false"
    validate_response("createVoiceDesign", 500, {"body": body, "headers": dict(response.headers)})


async def test_conflict_class_rejection_on_read_is_a_500_not_a_retryable_503() -> None:
    """A read never submits a Job, so this dead branch must not claim retryable."""
    store = RejectingReadStore()
    provider = VoiceDrafts(PublicJobs(VoiceFacts(), store.jobs_store), store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.get("/v1/nexus/voice-drafts/draft-anything")
    assert response.status_code == 500, response.text
    body = response.json()
    assert body["error"]["code"] == "voice_draft_contract_violation"
    assert body["error"]["retryable"] is False
    assert response.headers["X-Should-Retry"] == "false"
    validate_response("getVoiceDraft", 500, {"body": body, "headers": dict(response.headers)})


async def test_conflict_class_rejection_on_update_is_a_500_not_a_retryable_503() -> None:
    """A metadata write never submits a Job, so a conflict-class refusal is a defect."""
    store = RejectingUpdateStore()
    provider = VoiceDrafts(PublicJobs(VoiceFacts(), store.jobs_store), store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        assert created.status_code == 202, created.text
        response = await http.patch(
            "/v1/nexus/voice-drafts/" + created.json()["draft"]["id"],
            json={"expected_metadata_revision": 1, "display_name": "Synthetic"},
        )
    assert response.status_code == 500, response.text
    body = response.json()
    assert body["error"]["code"] == "voice_draft_contract_violation"
    assert body["error"]["type"] == "api_error"
    assert body["error"]["retryable"] is False
    assert response.headers["X-Should-Retry"] == "false"
    validate_response(
        "updateVoiceDraftMetadata", 500, {"body": body, "headers": dict(response.headers)}
    )


async def test_generate_outcome_unknown_is_a_retryable_503() -> None:
    store = DraftStore(LostRevisionStore())
    provider, _jobs = _provider(store)
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        created = await http.post(
            "/v1/nexus/voice-designs",
            json={
                "model": "tts-quality",
                "input": {"description": "Synthetic voice", "preview_text": "Synthetic preview"},
            },
        )
        assert created.status_code == 202, created.text
        lost = await http.post(
            "/v1/nexus/voice-drafts/" + created.json()["draft"]["id"] + "/generations",
            json={
                "expected_draft_revision": "1",
                "model": "tts-quality",
                "input": {
                    "description": "Synthetic next voice",
                    "preview_text": "Synthetic next preview",
                },
            },
            headers={"Idempotency-Key": "generate-lost-key"},
        )
    assert lost.status_code == 503, lost.text
    assert lost.json()["error"]["code"] == "voice_draft_outcome_unknown"
    assert lost.json()["error"]["type"] == "service_unavailable_error"
    assert lost.json()["error"]["retryable"] is True
    assert lost.headers["Cache-Control"] == "no-store"
    assert lost.headers["X-Should-Retry"] == "true"
    assert "operation_not_implemented" not in lost.text
    validate_response(
        "generateVoiceDraftRevision",
        503,
        {"body": lost.json(), "headers": dict(lost.headers)},
    )


class _RejectingValidationJobs:
    def __init__(self, code: str) -> None:
        self.code = code

    def submit(self, body: Any, *, request_id: str, idempotency_key: str | None) -> Any:
        raise JobAdmissionRejectedError(self.code)


class _ValidationTargetStore:
    def revision_target(self, draft_id: str, revision: str) -> dict[str, Any]:
        return {
            "kind": "clone",
            "status": "generating",
            "head_revision": revision,
            "workspace_id": "workspace-default",
            "binding": {"id": "tts-quality", "revision": "2"},
        }

    def draft_exists(self, draft_id: str) -> bool:
        return True


@pytest.mark.parametrize(
    ("code", "status", "wire", "kind", "retryable"),
    [
        (
            "voice_draft_not_candidate",
            422,
            "voice_draft_not_candidate",
            "invalid_request_error",
            False,
        ),
        ("asset_not_ready", 422, "voice_draft_input_unavailable", "invalid_request_error", False),
        (
            "job_binding_incomplete",
            422,
            "voice_draft_input_unavailable",
            "invalid_request_error",
            False,
        ),
        ("job_capacity_exhausted", 429, "voice_draft_capacity", "rate_limit_error", True),
    ],
)
async def test_validation_admission_refusals_are_declared_not_500(
    code: str, status: int, wire: str, kind: str, retryable: bool
) -> None:
    provider = VoiceDrafts(
        cast(Any, _RejectingValidationJobs(code)), cast(Any, _ValidationTargetStore())
    )
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/draft-1/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"]["code"] == wire
    assert body["error"]["type"] == kind
    assert body["error"]["retryable"] is retryable
    assert response.headers["X-Should-Retry"] == ("true" if retryable else "false")
    if status == 429:
        assert response.headers["Retry-After"] == "1"
    validate_response(
        "validateVoiceDraftRevision", status, {"body": body, "headers": dict(response.headers)}
    )


# The engine-side admission causes on a submitting operation. None of them is an
# input error: the published model is published and the input is ready, so answering
# 4xx hid a recovery that re-registering the engine performs, and the storage copy
# blamed the wrong component (#828 review M3).
@pytest.mark.parametrize(
    ("code", "status", "wire", "retryable", "recovery"),
    [
        (
            "engine_not_ready",
            503,
            "voice_draft_engine_unavailable",
            False,
            "--renew-readiness",
        ),
        (
            "engine_state_mismatch",
            503,
            "voice_draft_engine_unavailable",
            False,
            "re-register the engine",
        ),
        (
            "engine_resource_disabled",
            503,
            "voice_draft_engine_unavailable",
            False,
            "restore it",
        ),
        (
            "recipe_not_admitted",
            503,
            "voice_draft_engine_unavailable",
            False,
            "approved recipe",
        ),
        (
            "job_request_expired",
            422,
            "voice_draft_request_expired",
            False,
            "submit a new request",
        ),
        (
            "admission_state_invalid",
            500,
            "voice_draft_contract_violation",
            False,
            "deployment defect",
        ),
    ],
)
async def test_engine_side_admission_causes_state_their_own_recovery(
    code: str, status: int, wire: str, retryable: bool, recovery: str
) -> None:
    provider = VoiceDrafts(
        cast(Any, _RejectingValidationJobs(code)), cast(Any, _ValidationTargetStore())
    )
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/draft-1/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"]["code"] == wire
    assert body["error"]["retryable"] is retryable
    assert response.headers["X-Should-Retry"] == ("true" if retryable else "false")
    message = body["error"]["message"]
    # The message names the true cause and the step that clears it, and it never
    # claims the model or the input is the problem.
    assert recovery in message, message
    assert "Published model or ready input required." not in message
    if code != "admission_state_invalid":
        assert body["error"]["type"] == "service_unavailable_error" or status == 422
    validate_response(
        "validateVoiceDraftRevision", status, {"body": body, "headers": dict(response.headers)}
    )


async def test_the_five_engine_causes_do_not_share_one_message() -> None:
    # One code may carry several causes, but the message is what tells the operator
    # which step to take, so the causes must not collapse into one sentence.
    messages = {}
    for code in (
        "engine_not_ready",
        "engine_state_mismatch",
        "engine_resource_disabled",
        "recipe_not_admitted",
    ):
        provider = VoiceDrafts(
            cast(Any, _RejectingValidationJobs(code)), cast(Any, _ValidationTargetStore())
        )
        app = create_app(settings=_settings(), voice_drafts=provider)
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://localhost"
        ) as http:
            response = await http.post(
                "/v1/nexus/voice-drafts/draft-1/validations",
                json={"expected_draft_revision": "1", "validation_set_revision": "1"},
            )
        messages[code] = response.json()["error"]["message"]
    assert len(set(messages.values())) == len(messages), messages


async def test_a_concurrency_race_is_not_called_a_storage_outage() -> None:
    provider = VoiceDrafts(
        cast(Any, _RejectingValidationJobs("job_admission_contended")),
        cast(Any, _ValidationTargetStore()),
    )
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/draft-1/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "voice_draft_admission_contended"
    # A race is the one admission refusal the same request outlives.
    assert body["error"]["retryable"] is True
    assert response.headers["X-Should-Retry"] == "true"
    assert "settled" in body["error"]["message"]
    assert "storage" not in body["error"]["message"]
    validate_response(
        "validateVoiceDraftRevision", 503, {"body": body, "headers": dict(response.headers)}
    )


async def test_an_unmapped_admission_code_is_a_declared_defect_not_a_storage_answer() -> None:
    provider = VoiceDrafts(
        cast(Any, _RejectingValidationJobs("engine_retired")),
        cast(Any, _ValidationTargetStore()),
    )
    app = create_app(settings=_settings(), voice_drafts=provider)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as http:
        response = await http.post(
            "/v1/nexus/voice-drafts/draft-1/validations",
            json={"expected_draft_revision": "1", "validation_set_revision": "1"},
        )
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "voice_draft_contract_violation"
    assert body["error"]["type"] == "api_error"
    assert body["error"]["retryable"] is False
    validate_response(
        "validateVoiceDraftRevision", 500, {"body": body, "headers": dict(response.headers)}
    )
