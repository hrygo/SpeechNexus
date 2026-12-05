"""The gateway evidence is tied to the started file worker's frozen snapshot."""

import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from speechnexus_gateway.app import create_app
from speechnexus_gateway.application.barrier_control import GatewayBarrierService
from speechnexus_gateway.application.instance_drain import InstanceDrainService
from speechnexus_gateway.application.query_execution import ExecutionQueryService
from speechnexus_gateway.file_tts_runtime import load_file_tts_configuration
from tests.fake.execution import InMemorySubmissionLedger, fake_ingress
from tests.fake.file_tts_configuration import write_tts_configuration
from tests.unit.gateway.test_barrier_http import HEADERS, settings_for
from tests.unit.gateway.test_file_tts_runtime import configured

PATH = "/internal/v1/tts-configuration-evidence"
READINESS_PATH = "/internal/v1/tts-readiness-observation"
NATIVE_TOKEN = "a" * 64
VALID_DIRECTORY = b'{"object":"list","data":[{"object":"model","id":"synthetic-tts"}]}'
ANONYMOUS_READ = ("/v1/models", None)
AUTHENTICATED_READ = ("/v1/models", f"Bearer {NATIVE_TOKEN}")


@pytest.fixture
def local_control(monkeypatch: pytest.MonkeyPatch) -> None:
    ingress, ledger = fake_ingress(), InMemorySubmissionLedger()

    def build(_: Any) -> tuple[Any, ...]:
        return (
            GatewayBarrierService(ingress=ingress, ledger=ledger),
            ExecutionQueryService(ingress=ingress, ledger=ledger),
            InstanceDrainService(ingress=ingress, ledger=ledger),
            SimpleNamespace(close=lambda: None),
            SimpleNamespace(close=lambda: None),
            None,
            ingress,
            ledger,
        )

    monkeypatch.setattr("speechnexus_gateway.app._build_control", build)


@dataclass
class ModelDirectory:
    port: int
    token: str = NATIVE_TOKEN
    requires_auth: bool = True
    model_id: str = "synthetic-tts"
    status: int = 200
    body: bytes | None = None
    calls: list[tuple[str, str | None]] = field(default_factory=list)


@pytest.fixture
def model_directory() -> Iterator[ModelDirectory]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            authorization = self.headers.get("Authorization")
            directory.calls.append((self.path, authorization))
            if self.path != "/v1/models":
                self.send_error(404)
                return
            if directory.requires_auth and authorization != f"Bearer {directory.token}":
                self.send_error(401)
                return
            payload = directory.body
            if payload is None:
                payload = json.dumps(
                    {"object": "list", "data": [{"object": "model", "id": directory.model_id}]}
                ).encode()
            self.send_response(directory.status)
            self.send_header("Location", "/wrong-target")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        directory = ModelDirectory(server.server_port)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield directory
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.usefixtures("local_control")
async def test_evidence_requires_running_snapshot_and_authentication(tmp_path: Path) -> None:
    path, _ = write_tts_configuration(tmp_path / "deployment")
    settings = configured(tmp_path, path)
    expected = load_file_tts_configuration(settings)
    assert expected is not None
    app = create_app(settings=settings)
    path.write_text("changed after startup snapshot")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(PATH, headers=HEADERS)).status_code == 503
        assert (await client.get(PATH)).status_code == 401
        async with app.router.lifespan_context(app):
            assert (
                await client.get(PATH, headers={"Authorization": "Bearer wrong"})
            ).status_code == 401
            response = await client.get(PATH, headers=HEADERS)
            assert response.status_code == 200
            body = response.json()
            explicit = await client.get(PATH + "?pool_id=tts-batch", headers=HEADERS)
            assert explicit.status_code == 200
            assert explicit.json() | {"observed_at": body["observed_at"]} == body
            assert (
                await client.get(PATH + "?pool_id=tts-realtime", headers=HEADERS)
            ).status_code == 503
            assert body == {
                "gateway_policy_digest": expected.policy.digest,
                "policy_revision_id": "policy-tts",
                "voice_id": "voice-demo",
                "voice_revision": "1",
                "voice_revision_id": "voice-rev-1",
                "native_speaker_id": "Vivian",
                "binding_revision_id": "binding-tts",
                "node_id": "node-1",
                "gateway_id": "gateway-1",
                "instance_id": "instance-tts",
                "instance_generation": 1,
                "observed_at": body["observed_at"],
            }
            assert "synthetic-secret" not in response.text and "instructions" not in response.text
            runtime = app.state.file_execution_runtime
            runtime._accepting = False
            assert (await client.get(PATH, headers=HEADERS)).status_code == 503
            runtime._accepting = True
        assert (await client.get(PATH, headers=HEADERS)).status_code == 503


async def test_no_tts_is_unavailable(tmp_path: Path) -> None:
    app = create_app(settings=settings_for(tmp_path))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(PATH, headers=HEADERS)).status_code == 503
        assert (await client.get(READINESS_PATH, headers=HEADERS)).status_code == 503


@pytest.mark.usefixtures("local_control")
async def test_readiness_uses_the_running_workers_authenticated_endpoint(
    tmp_path: Path, model_directory: ModelDirectory
) -> None:
    path, deployment = write_tts_configuration(tmp_path / "deployment", port=model_directory.port)
    app = create_app(settings=configured(tmp_path, path))
    await asyncio.to_thread(
        Path(deployment["controlled_endpoint_file"]).write_text, "changed after startup snapshot"
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get(READINESS_PATH, headers=HEADERS)).status_code == 503
        async with app.router.lifespan_context(app):
            assert (await client.get(READINESS_PATH)).status_code == 401
            assert model_directory.calls == []
            response = await client.get(READINESS_PATH, headers=HEADERS)
            assert response.status_code == 200
            assert response.headers["Cache-Control"] == "no-store"
            body = response.json()
            assert body == {
                "pool_id": "tts-batch",
                "target_node_id": "node-1",
                "gateway_id": "gateway-1",
                "instance_id": "instance-tts",
                "instance_generation": 1,
                "binding_revision_id": "binding-tts",
                "served_model": "synthetic-tts",
                "verified_at": body["verified_at"],
                "proof_kind": "vllm_gateway_model_directory_v1",
            }
            assert model_directory.calls == [ANONYMOUS_READ, AUTHENTICATED_READ]
            assert NATIVE_TOKEN not in response.text and "127.0.0.1" not in response.text
            repeat = await client.get(READINESS_PATH, headers=HEADERS)
            assert datetime.fromisoformat(repeat.json()["verified_at"]) > datetime.fromisoformat(
                body["verified_at"]
            )
            assert model_directory.calls == [ANONYMOUS_READ, AUTHENTICATED_READ] * 2
            runtime = app.state.file_execution_runtime
            runtime._accepting = False
            assert (await client.get(READINESS_PATH, headers=HEADERS)).status_code == 503
            assert len(model_directory.calls) == 4
            runtime._accepting = True
        assert (await client.get(READINESS_PATH, headers=HEADERS)).status_code == 503


@pytest.mark.usefixtures("local_control")
@pytest.mark.parametrize(
    ("field_name", "wrong_value"),
    [
        ("requires_auth", False),
        ("token", "b" * 64),
        ("model_id", "wrong-generation-model"),
        ("status", 302),
        ("body", b'{"object":"list","data":[],"data":[{"object":"model","id":"synthetic-tts"}]}'),
        ("body", VALID_DIRECTORY + b" " * (64 * 1024)),
    ],
    ids=[
        "auth-blind",
        "wrong-native-token",
        "wrong-model",
        "redirect",
        "duplicate-field",
        "oversized",
    ],
)
async def test_unverified_native_hop_supplies_no_readiness_evidence(
    tmp_path: Path, model_directory: ModelDirectory, field_name: str, wrong_value: str | int | bytes
) -> None:
    path, _ = write_tts_configuration(tmp_path / "deployment", port=model_directory.port)
    app = create_app(settings=configured(tmp_path, path))
    setattr(model_directory, field_name, wrong_value)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        assert (await client.get(PATH, headers=HEADERS)).status_code == 200
        response = await client.get(READINESS_PATH, headers=HEADERS)
        assert response.status_code == 503
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json()["error"]["code"] == "control_store_unavailable"
        expected_calls: list[tuple[str, str | None]] = [ANONYMOUS_READ]
        if field_name != "requires_auth":
            expected_calls.append(AUTHENTICATED_READ)
        assert model_directory.calls == expected_calls
        assert NATIVE_TOKEN not in response.text and "127.0.0.1" not in response.text
