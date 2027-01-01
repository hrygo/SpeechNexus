"""Transport-only gateway client: exact bodies, five failure classes and safe reads."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPSServer
from pathlib import Path
from threading import Thread
from typing import Any, Literal, cast

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from speechnexus_contracts.execution import parse
from speechnexus_contracts.execution_models import (
    ArtifactStorageReference,
    SubmitExecutionRequest,
    TtsReadinessObservation,
)

from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.infrastructure.gateway_execution_client import (
    GatewayConnectionError,
    GatewayExecutionClient,
    GatewayRejectedError,
    GatewayResponseError,
    GatewayResultObjectError,
    GatewayServerError,
    GatewayTimeoutError,
    MinioExecutionResultObjects,
)
from tests.support.runtime_controller_tls import tls_files
from tests.unit.backend.test_health import _settings

ROOT = Path(__file__).resolve().parents[3]
TOKEN = "synthetic-gateway-component-token"
DIGEST = "sha256:" + "a" * 64


def contract_command(index: int = 0) -> dict[str, Any]:
    schema = json.loads((ROOT / "contracts/internal/execution-command.schema.json").read_text())
    return cast(dict[str, Any], copy.deepcopy(schema["examples"][index]))


def submit_request() -> SubmitExecutionRequest:
    request = cast(
        SubmitExecutionRequest,
        {
            "submit_intent_id": "intent-1",
            "lease_id": "lease-1",
            "operation_id": "operation-1",
            "attempt_id": "attempt-1",
            "stage_id": "stage-1",
            "workspace_id": "workspace-1",
            "pool_id": "asr-batch",
            "host_node_id": "node-1",
            "gateway_id": "gateway-1",
            "instance_id": "instance-1",
            "instance_generation": 1,
            "binding_revision_id": "binding-1",
            "policy_revision_id": "policy-1",
            "voice_revision_id": None,
            "fencing_token": 7,
            "command_digest": DIGEST,
            "command": contract_command(),
            "deadline_at": "2026-10-27T15:00:00+00:00",
            "max_output_audio_ms": None,
            "sample_rate_hz": None,
        },
    )
    parse("SubmitExecutionRequest", request)
    return request


def submit_response() -> dict[str, Any]:
    return {
        "submit_intent_id": "intent-1",
        "lease_id": "lease-1",
        "operation_id": "operation-1",
        "attempt_id": "attempt-1",
        "stage_id": "stage-1",
        "workspace_id": "workspace-1",
        "pool_id": "asr-batch",
        "host_node_id": "node-1",
        "gateway_id": "gateway-1",
        "instance_id": "instance-1",
        "instance_generation": 1,
        "binding_revision_id": "binding-1",
        "policy_revision_id": "policy-1",
        "voice_revision_id": None,
        "fencing_token": 7,
        "command_digest": DIGEST,
        "deadline_at": "2026-10-27T15:00:00+00:00",
        "dispatched_at": "2026-10-27T14:59:00+00:00",
        "sample_rate_hz": None,
        "execution_state": "executing",
        "cleanup_state": "pending",
        "idempotent_replay": False,
        "recorded_at": "2026-10-27T14:59:00+00:00",
    }


def status_response() -> dict[str, Any]:
    response = submit_response()
    del response["idempotent_replay"]
    del response["recorded_at"]
    response.update(
        stop_evidence_kind="none",
        updated_at="2026-10-27T14:59:01+00:00",
    )
    return response


def error_envelope(code: str, *, retryable: bool, recovery: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": code,
        "message": "synthetic gateway refusal",
        "retryable": retryable,
    }
    if recovery is not None:
        error["recovery"] = recovery
    return {"error": error}


def client(
    handler: Any,
    *,
    timeout_seconds: float = 1.0,
    max_retries: int = 2,
) -> GatewayExecutionClient:
    return GatewayExecutionClient(
        base_url="http://gateway.test",
        credential=SecretStr(TOKEN),
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        backoff_seconds=0.0,
        _transport=httpx.MockTransport(handler),
    )


async def test_submit_posts_the_exact_contract_body_and_parses_the_response() -> None:
    request = submit_request()
    response = submit_response()
    calls: list[httpx.Request] = []

    def handler(sent: httpx.Request) -> httpx.Response:
        calls.append(sent)
        return httpx.Response(200, json=response)

    async with client(handler) as gateway:
        result = await gateway.submit(request)

    assert result == response
    assert len(calls) == 1
    sent = calls[0]
    assert sent.method == "POST"
    assert str(sent.url) == "http://gateway.test/internal/v1/executions/submit"
    assert sent.headers["authorization"] == "Bearer " + TOKEN
    assert sent.headers["content-type"] == "application/json"
    assert sent.headers["accept-encoding"] == "identity"
    assert sent.headers["x-request-id"]
    expected = json.dumps(
        request, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()
    assert sent.content == expected
    assert json.loads(sent.content) == request


@pytest.mark.parametrize("changed_lease", [False, True])
async def test_realtime_prepare_checks_that_the_receipt_names_the_original(
    changed_lease: bool,
) -> None:
    request = submit_request()
    request["pool_id"] = "asr-realtime"
    command = contract_command(1)
    command.update(
        task_kind="asr_realtime",
        stage_role="asr_review",
        audio={"stream_id": "stream-1", "stream_epoch": 1},
    )
    request = parse("SubmitExecutionRequest", {**request, "command": command})
    response = {
        **submit_response(),
        "pool_id": "asr-realtime",
        "lease_id": "another-lease" if changed_lease else request["lease_id"],
        "execution_state": "submitting",
        "dispatched_at": None,
        "deadline_at": "2026-10-27T15:00:00Z",
    }
    calls: list[httpx.Request] = []

    def handler(sent: httpx.Request) -> httpx.Response:
        calls.append(sent)
        return httpx.Response(200, json=response)

    async with client(handler) as gateway:
        if changed_lease:
            with pytest.raises(GatewayResponseError) as caught:
                await gateway.prepare_realtime(request)
            assert caught.value.request_may_have_run
        else:
            assert await gateway.prepare_realtime(request) == response

    assert len(calls) == 1
    assert calls[0].method == "POST"
    assert calls[0].url.path == "/internal/v1/executions/realtime/prepare"
    assert json.loads(calls[0].content) == request


async def test_connection_failure_is_classified_and_submit_is_not_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("synthetic connect failure", request=request)

    async with client(handler, max_retries=4) as gateway:
        with pytest.raises(GatewayConnectionError) as caught:
            await gateway.submit(submit_request())

    error = caught.value
    assert error.kind == "connection"
    assert error.request_may_have_run is False
    assert calls == 1
    assert TOKEN not in str(error) and TOKEN not in repr(error)


async def test_a_4xx_answer_is_a_semantic_rejection_without_retry() -> None:
    calls = 0
    envelope = error_envelope(
        "submit_intent_conflict", retryable=False, recovery="query_current_authority"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(409, json=envelope)

    async with client(handler, max_retries=4) as gateway:
        with pytest.raises(GatewayRejectedError) as caught:
            await gateway.submit(submit_request())

    error = caught.value
    assert error.kind == "rejected"
    assert error.status_code == 409
    assert error.gateway_code == "submit_intent_conflict"
    assert error.recovery == "query_current_authority"
    assert error.retryable is False
    assert error.request_may_have_run is True
    assert calls == 1
    assert TOKEN not in str(error)


async def test_a_5xx_answer_is_a_server_failure_and_submit_is_not_retried() -> None:
    calls = 0
    envelope = error_envelope(
        "control_store_unavailable", retryable=True, recovery="retry_transaction"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, json=envelope)

    async with client(handler, max_retries=4) as gateway:
        with pytest.raises(GatewayServerError) as caught:
            await gateway.submit(submit_request())

    error = caught.value
    assert error.kind == "server"
    assert error.status_code == 503
    assert error.gateway_code == "control_store_unavailable"
    assert error.recovery == "retry_transaction"
    assert error.retryable is True
    assert calls == 1


async def test_a_deadline_is_classified_as_timeout_without_submit_retry() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=submit_response())

    async with client(handler, timeout_seconds=0.01, max_retries=4) as gateway:
        with pytest.raises(GatewayTimeoutError) as caught:
            await gateway.submit(submit_request())

    error = caught.value
    assert error.kind == "timeout"
    assert error.request_may_have_run is True
    assert calls == 1
    assert TOKEN not in str(error)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            200,
            content=b"not-json",
            headers={"content-type": "application/json"},
        ),
        httpx.Response(200, json={"submit_intent_id": "intent-1"}),
    ],
)
async def test_a_success_body_outside_the_schema_is_a_protocol_error(
    response: httpx.Response,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return response

    async with client(handler) as gateway:
        with pytest.raises(GatewayResponseError) as caught:
            await gateway.submit(submit_request())

    assert caught.value.kind == "invalid_response"
    assert caught.value.request_may_have_run is True


async def test_query_retries_a_transient_5xx_and_reads_the_original_identity() -> None:
    calls: list[httpx.Request] = []
    envelope = error_envelope(
        "control_store_unavailable", retryable=True, recovery="retry_transaction"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json=envelope)
        return httpx.Response(200, json=status_response())

    async with client(handler, max_retries=1) as gateway:
        result = await gateway.query("intent-1")

    assert result == status_response()
    assert len(calls) == 2
    assert all(call.method == "GET" for call in calls)
    assert all(
        str(call.url) == "http://gateway.test/internal/v1/executions/intent-1" for call in calls
    )
    assert all(call.headers["authorization"] == "Bearer " + TOKEN for call in calls)


@pytest.mark.parametrize("claim", [None, "received", "claimed"])
async def test_original_query_consumes_abort_recovery_without_writing(claim: str | None) -> None:
    response = status_response()
    response["abort_recovery"] = {
        "execution_request_digest": DIGEST,
        "document_state": "verified",
        "receipt": None
        if claim is None
        else {
            "abort_request_digest": "sha256:" + "b" * 64,
            "received_at": "2026-10-27T14:59:00Z",
            "claim_state": claim,
            "claimed_at": "2026-10-27T14:59:01Z" if claim == "claimed" else None,
        },
    }
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json=response,
            headers={"content-type": "application/vnd.speechnexus.execution-recovery.v1+json"},
        )

    async with client(handler) as gateway:
        result = await gateway.query_abort_recovery("intent-1")
    assert result == response
    assert calls[0].headers["accept"] == "application/vnd.speechnexus.execution-recovery.v1+json"
    assert [(r.method, r.url.path, r.content) for r in calls] == [
        ("GET", "/internal/v1/executions/intent-1", b"")
    ]


async def test_original_query_rejects_abort_projection_with_private_body() -> None:
    response = status_response()
    response["abort_recovery"] = {
        "execution_request_digest": DIGEST,
        "document_state": "verified",
        "receipt": None,
        "request_document": "synthetic-private-marker",
    }
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json=response,
            headers={"content-type": "application/vnd.speechnexus.execution-recovery.v1+json"},
        )

    async with client(handler) as gateway:
        with pytest.raises(GatewayResponseError):
            await gateway.query_abort_recovery("intent-1")
    assert len(calls) == 1 and calls[0].method == "GET"


async def test_staging_result_reads_the_private_receipt_path() -> None:
    calls: list[httpx.Request] = []
    receipt = {
        "submit_intent_id": "intent-1",
        "request_digest": "sha256:" + "b" * 64,
        "staging_result": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=receipt)

    async with client(handler) as gateway:
        result = await gateway.staging_result("intent-1")

    assert result == receipt
    assert str(calls[0].url) == (
        "http://gateway.test/internal/v1/executions/intent-1/staging-result"
    )


async def test_from_settings_requires_a_paired_credential_and_hides_it() -> None:
    base = _settings()
    with pytest.raises(ValueError):
        GatewayExecutionClient.from_settings(base)
    with pytest.raises(ValidationError):
        Settings(**(base.model_dump() | {"execution_gateway_base_url": "https://gateway.test"}))

    configured = Settings(
        **(
            base.model_dump()
            | {
                "execution_gateway_base_url": "https://gateway.test",
                "execution_gateway_component_credential": SecretStr(TOKEN),
            }
        )
    )
    gateway = GatewayExecutionClient.from_settings(configured)
    try:
        assert TOKEN not in repr(gateway)
    finally:
        await gateway.aclose()


class _FakeObjectResponse:
    def __init__(
        self,
        body: bytes,
        *,
        version: str,
        content_range: str | None = None,
        content_length: str | None = None,
    ) -> None:
        self.status = 206
        self._body = body
        self.headers = {
            "x-amz-version-id": version,
            "content-range": content_range or f"bytes 0-{len(body) - 1}/{len(body)}",
            "content-length": content_length or str(len(body)),
        }
        self.closed = False
        self.released = False

    def read(self, size: int) -> bytes:
        return self._body[:size]

    def close(self) -> None:
        self.closed = True

    def release_conn(self) -> None:
        self.released = True


class _FakeObjectClient:
    def __init__(self, response: _FakeObjectResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, str, int, int, str]] = []

    def get_object(
        self,
        bucket: str,
        object_name: str,
        *,
        offset: int,
        length: int,
        version_id: str,
    ) -> _FakeObjectResponse:
        self.calls.append((bucket, object_name, offset, length, version_id))
        return self.response


def result_reference(body: bytes, *, bucket: str = "test") -> ArtifactStorageReference:
    return cast(
        ArtifactStorageReference,
        {
            "asset_or_artifact_id": "result-1",
            "workspace_id": "workspace-1",
            "storage_bucket": bucket,
            "object_key": "private/execution-results/result-1/transcription.json",
            "content_sha256": "sha256:" + hashlib.sha256(body).hexdigest(),
            "byte_length": len(body),
        },
    )


def result_reader(fake: _FakeObjectClient) -> MinioExecutionResultObjects:
    return MinioExecutionResultObjects(
        endpoint="http://127.0.0.1:9000",
        bucket="test",
        access_key="synthetic-access",
        secret_key="synthetic-secret",
        _client=fake,
    )


def test_result_reader_verifies_the_fixed_version_length_and_digest() -> None:
    body = b'{"text":"ok"}'
    response = _FakeObjectResponse(body, version="version-1")
    fake = _FakeObjectClient(response)

    assert result_reader(fake).read_json(result_reference(body), "version-1") == {"text": "ok"}
    assert fake.calls == [
        ("test", "private/execution-results/result-1/transcription.json", 0, len(body), "version-1")
    ]
    assert response.closed is True and response.released is True


def test_result_reader_rejects_another_bucket_without_touching_storage() -> None:
    body = b'{"text":"ok"}'
    fake = _FakeObjectClient(_FakeObjectResponse(body, version="version-1"))

    with pytest.raises(GatewayResultObjectError) as caught:
        result_reader(fake).read(result_reference(body, bucket="other"), "version-1")

    assert caught.value.code == "result_object_scope_rejected"
    assert fake.calls == []


def test_result_reader_rejects_a_body_that_does_not_match_the_receipt() -> None:
    body = b'{"text":"ok"}'
    tampered = b'{"text":"no"}'
    fake = _FakeObjectClient(_FakeObjectResponse(tampered, version="version-1"))

    with pytest.raises(GatewayResultObjectError) as caught:
        result_reader(fake).read(result_reference(body), "version-1")

    assert caught.value.code == "result_object_mismatch"


def test_result_reader_rejects_a_different_storage_version() -> None:
    body = b'{"text":"ok"}'
    fake = _FakeObjectClient(_FakeObjectResponse(body, version="version-2"))

    with pytest.raises(GatewayResultObjectError) as caught:
        result_reader(fake).read(result_reference(body), "version-1")

    assert caught.value.code == "result_object_mismatch"


@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("pool_id", [None, "tts-realtime"])
async def test_tts_configuration_evidence_is_authenticated_and_validated(
    malformed: bool, pool_id: Literal["tts-realtime"] | None
) -> None:
    evidence = {
        "gateway_policy_digest": DIGEST,
        "policy_revision_id": "policy-1",
        "voice_id": "voice-1",
        "voice_revision": "1",
        "voice_revision_id": "voice-revision-1",
        "native_speaker_id": "speaker-1",
        "binding_revision_id": "binding-1",
        "node_id": "node-1",
        "gateway_id": "gateway-1",
        "instance_id": "instance-1",
        "instance_generation": 0 if malformed else 1,
        "observed_at": "2026-11-02T10:00:00Z",
    }

    def handler(sent: httpx.Request) -> httpx.Response:
        assert sent.url.path == "/internal/v1/tts-configuration-evidence"
        assert dict(sent.url.params) == ({} if pool_id is None else {"pool_id": pool_id})
        assert sent.headers["authorization"] == f"Bearer {TOKEN}"
        return httpx.Response(200, json=evidence)

    async with client(handler) as gateway:
        if malformed:
            with pytest.raises(GatewayResponseError):
                await gateway.query_tts_configuration_evidence(pool_id=pool_id)
        else:
            assert await gateway.query_tts_configuration_evidence(pool_id=pool_id) == evidence


def tts_readiness_evidence() -> TtsReadinessObservation:
    return {
        "pool_id": "tts-batch",
        "target_node_id": "node-1",
        "gateway_id": "gateway-1",
        "instance_id": "instance-1",
        "instance_generation": 1,
        "binding_revision_id": "binding-1",
        "served_model": "synthetic-tts",
        "verified_at": "2026-12-02T10:00:00Z",
        "proof_kind": "vllm_gateway_model_directory_v1",
    }


@pytest.mark.parametrize(
    ("kind", "rejection"),
    [
        ("asr", None),
        ("asr", "wrong_pool"),
        ("asr", "cacheable"),
        ("asr", "wrong_request"),
        ("tts", None),
        ("tts", "wrong_pool"),
    ],
)
async def test_file_readiness_observation_is_authenticated_and_validated(
    kind: str, rejection: str | None
) -> None:
    evidence = dict(tts_readiness_evidence())
    evidence["pool_id"] = "asr-realtime" if rejection == "wrong_pool" else f"{kind}-batch"

    def handler(sent: httpx.Request) -> httpx.Response:
        assert sent.method == "GET"
        assert sent.url.path == f"/internal/v1/{kind}-readiness-observation"
        assert sent.headers["authorization"] == f"Bearer {TOKEN}"
        cache_control = "max-age=60" if rejection == "cacheable" else "no-store"
        request_id = (
            "another-request" if rejection == "wrong_request" else sent.headers["x-request-id"]
        )
        return httpx.Response(
            200, json=evidence, headers={"Cache-Control": cache_control, "X-Request-ID": request_id}
        )

    async with client(handler) as gateway:
        query = (
            gateway.query_asr_readiness_observation
            if kind == "asr"
            else gateway.query_tts_readiness_observation
        )
        if rejection is None:
            assert await query() == evidence
        else:
            with pytest.raises(GatewayResponseError):
                await query()


async def test_tts_readiness_observation_accepts_a_verified_private_ca(tmp_path: Path) -> None:
    tls = await asyncio.to_thread(tls_files, tmp_path / "gateway-pki")
    evidence = tts_readiness_evidence()
    received: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            received.append((self.path, self.headers.get("Authorization")))
            payload = json.dumps(evidence).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPSServer(
        ("127.0.0.1", 0), Handler, certfile=tls.certificate, keyfile=tls.key
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for context in (None, tls.client_context()):
                async with GatewayExecutionClient(
                    base_url=f"https://127.0.0.1:{server.server_port}",
                    credential=SecretStr(TOKEN),
                    timeout_seconds=2,
                    max_retries=0,
                    backoff_seconds=0,
                    ssl_context=context,
                ) as gateway:
                    if context is None:
                        with pytest.raises(GatewayConnectionError):
                            await gateway.query_tts_readiness_observation()
                        assert received == []
                    else:
                        assert await gateway.query_tts_readiness_observation() == evidence
        finally:
            await asyncio.to_thread(server.shutdown)
            thread.join()

    assert received == [("/internal/v1/tts-readiness-observation", f"Bearer {TOKEN}")]


def test_gateway_client_rejects_tls_context_without_peer_identity_check() -> None:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False

    with pytest.raises(ValueError, match="verifies the execution-gateway peer"):
        GatewayExecutionClient(
            base_url="https://127.0.0.1",
            credential=SecretStr(TOKEN),
            timeout_seconds=1,
            max_retries=0,
            backoff_seconds=0,
            ssl_context=context,
        )
