"""Native auth must be effective before warmup/ready, including reused containers."""

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
from tests.fake.controller import InMemoryStopCheckpoints, build_request, build_template
from tests.fake.docker_api import FakeDockerEngine

from speechnexus_node_controller.domain.intents import (
    ObservedInstanceState,
    RuntimeActionKind,
    UnapprovedRuntimeTemplateError,
)
from speechnexus_node_controller.domain.templates import (
    ApprovedRuntimeTemplate,
    EngineAuthKind,
    ReadinessKind,
    ReadinessRule,
    WarmupRequest,
)
from speechnexus_node_controller.infrastructure import docker_runtime
from speechnexus_node_controller.infrastructure.docker_runtime import DockerNodeRuntime
from speechnexus_node_controller.infrastructure.engine_credentials import EngineCredentials
from speechnexus_node_controller.infrastructure.native_evidence import (
    controller_artifact_digest,
    template_digest,
)

CREDENTIALS = EngineCredentials("00" * 32)
_STARTED = "2026-12-02T09:08:07.123456789Z"
_RESTARTED = "2026-12-02T09:08:07.123456790Z"
_SERVED_MODEL = "synthetic-tts"


def test_native_evidence_digests_are_stable_and_template_sensitive(tmp_path: Path) -> None:
    approved = template(tmp_path, 8000)
    assert controller_artifact_digest() == controller_artifact_digest()
    assert template_digest(approved) == template_digest(approved)
    assert template_digest(replace(approved, gpu_device_count=1)) != template_digest(approved)


def test_controller_inventory_refuses_linked_package_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from speechnexus_node_controller.infrastructure import native_evidence

    package = tmp_path / "package"
    module = package / "infrastructure" / "native_evidence.py"
    module.parent.mkdir(parents=True)
    module.write_text("synthetic")
    (package / "linked").symlink_to(module.parent, target_is_directory=True)
    monkeypatch.setattr(native_evidence, "__file__", str(module))
    with pytest.raises(ValueError, match="symlink"):
        native_evidence.controller_artifact_digest()


@pytest.fixture
def native_server() -> Iterator[tuple[ThreadingHTTPServer, list[str], list[str]]]:
    # This HTTP double checks the same bearer value, not the actual vLLM middleware.
    expected = [CREDENTIALS.for_instance(build_request())]
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            header = self.headers.get("Authorization", "")
            seen.append(header)
            self.send_response(200 if header == "Bearer " + expected[0] else 401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            header = self.headers.get("Authorization", "")
            seen.append(f"GET {self.path} {header}")
            authenticated = header == "Bearer " + expected[0]
            body = json.dumps(
                {"object": "list", "data": [{"object": "model", "id": _SERVED_MODEL}]}
            ).encode()
            self.send_response(200 if authenticated and self.path == "/v1/models" else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield server, seen, expected
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


def template(
    tmp_path: Path, port: int, path: str = "/v1/audio/transcriptions"
) -> ApprovedRuntimeTemplate:
    body = tmp_path / "synthetic-warmup"
    body.write_bytes(b"synthetic bounded warmup")
    return replace(
        build_template(
            command=("--model", "/artifacts/synthetic"),
            readiness=ReadinessRule(
                ReadinessKind.HTTP_WARMUP_OK,
                port=port,
                warmup=WarmupRequest(
                    path=path,
                    content_type="application/octet-stream",
                    body_path=str(body),
                    body_sha256="sha256:" + hashlib.sha256(body.read_bytes()).hexdigest(),
                    attempts=1,
                ),
            ),
        ),
        engine_auth=EngineAuthKind.VLLM_API_KEY_V1,
    )


def tts_model_template(
    tmp_path: Path, port: int, model: str = _SERVED_MODEL
) -> ApprovedRuntimeTemplate:
    approved = template(tmp_path, port, "/v1/audio/speech")
    warmup = approved.readiness.warmup
    assert warmup is not None
    content = json.dumps({"model": model, "input": "synthetic bounded warmup"}).encode()
    Path(warmup.body_path).write_bytes(content)
    warmup = replace(
        warmup,
        content_type="application/json",
        body_sha256="sha256:" + hashlib.sha256(content).hexdigest(),
    )
    return replace(
        approved,
        allowed_pool_ids=frozenset({"tts-batch"}),
        variant_slot="synthetic-tts",
        readiness=replace(approved.readiness, warmup=warmup),
    )


def runtime(
    engine: FakeDockerEngine, credentials: EngineCredentials | None = CREDENTIALS
) -> DockerNodeRuntime:
    return DockerNodeRuntime(
        api=engine,
        node_id="node-local-1",
        stop_checkpoints=InMemoryStopCheckpoints(),
        engine_credentials=credentials,
    )


@pytest.mark.parametrize("path", ["/v1/audio/transcriptions", "/v1/audio/speech"])
def test_prepare_installs_native_key_and_authenticates_actual_warmup(
    tmp_path: Path,
    native_server: Any,
    path: str,
) -> None:
    server, seen, _ = native_server
    approved = template(tmp_path, server.server_port, path)
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest}, addresses=("127.0.0.1",)
    )
    adapter = runtime(engine)
    observed = adapter.prepare(build_request(), approved)
    key = CREDENTIALS.for_instance(build_request())
    assert observed.observed_instance_state is ObservedInstanceState.READY
    evidence = observed.native_runtime_evidence
    assert evidence is not None
    assert evidence.image_digest == approved.image_digest
    assert evidence.native_auth_kind == "vllm_api_key_v1"
    assert evidence.template_digest.startswith("sha256:")
    assert evidence.controller_artifact_digest.startswith("sha256:")
    assert key not in repr(evidence)
    assert engine.created[0].environment == ("VLLM_API_KEY=" + key,)
    assert seen == ["Bearer " + key]
    assert key not in repr(engine.inspect_container(engine.created[0].container_id))
    # A restarted controller rechecks and rewarms the same container, not a new one.
    assert (
        runtime(engine).prepare(build_request(), approved).observed_instance_state
        is ObservedInstanceState.READY
    )
    assert len(engine.created) == 1
    assert seen == ["Bearer " + key] * 2


def test_native_identity_reads_current_exact_process_without_inference(
    tmp_path: Path, native_server: Any
) -> None:
    server, seen, _ = native_server
    approved = template(tmp_path, server.server_port, "/v1/audio/speech")
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest},
        addresses=("127.0.0.1",),
        started_at=_STARTED,
    )
    original = build_request()
    prepared = runtime(engine).prepare(original, approved)
    pin = prepared.native_runtime_identity
    assert pin is not None
    assert (pin.sandbox_id, pin.container_id, pin.started_at) == (
        engine.created[0].container_id,
        engine.created[0].container_id,
        _STARTED,
    )

    restarted_controller = runtime(engine)
    assert restarted_controller.native_identity(original, approved) == pin
    assert (
        restarted_controller.native_identity(replace(original, fencing_token=2), approved) is None
    )
    engine.created[0].started_at = _RESTARTED
    current = restarted_controller.native_identity(original, approved)
    assert current == replace(pin, started_at=_RESTARTED)
    engine.created[0].restarting = True
    assert restarted_controller.native_identity(original, approved) is None
    assert len(seen) == 1


@pytest.mark.parametrize("change", [None, "restart", "late"])
def test_native_model_directory_requires_continuity_before_and_after_the_probe(
    tmp_path: Path, native_server: Any, monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    server, seen, expected = native_server
    approved = tts_model_template(tmp_path, server.server_port)
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest},
        addresses=("127.0.0.1",),
        started_at=_STARTED,
    )
    original = build_request(pool_id="tts-batch")
    expected[0] = CREDENTIALS.for_instance(original)
    adapter = runtime(engine)
    pin = adapter.prepare(original, approved).native_runtime_identity
    assert pin is not None
    clock = [100.0]
    called: list[str] = []

    def model_directory(
        address: str,
        port: int,
        supplied_template: ApprovedRuntimeTemplate,
        authorization: str,
        *,
        deadline: float,
        monotonic: Callable[[], float],
    ) -> str:
        assert (address, port) == ("127.0.0.1", server.server_port)
        assert supplied_template == approved
        assert authorization == "Bearer " + CREDENTIALS.for_instance(original)
        assert deadline > monotonic() == clock[0]
        called.append(address)
        if change == "restart":
            engine.created[0].started_at = _RESTARTED
        if change == "late":
            clock[0] = deadline + 1
        return _SERVED_MODEL

    monkeypatch.setattr(docker_runtime, "probe_model_directory", model_directory)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    assert (
        adapter.probe_native_continuity(original, approved, replace(pin, started_at=_RESTARTED))
        is None
    )
    assert called == []
    assert adapter.probe_native_continuity(original, approved, pin) == (
        _SERVED_MODEL if change is None else None
    )
    assert called == ["127.0.0.1"]
    assert len(seen) == 1


@pytest.mark.parametrize(
    ("change", "model"),
    [
        (None, _SERVED_MODEL),
        ("wrong_model", "not-served"),
        ("invalid_alias", "synthetic/tts"),
        ("wrong_credential", _SERVED_MODEL),
    ],
)
def test_docker_probes_the_approved_model_through_the_authenticated_directory(
    tmp_path: Path, native_server: Any, change: str | None, model: str
) -> None:
    server, seen, expected = native_server
    approved = tts_model_template(tmp_path, server.server_port, model)
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest},
        addresses=("127.0.0.1",),
        started_at=_STARTED,
    )
    original = build_request(pool_id="tts-batch")
    expected[0] = CREDENTIALS.for_instance(original)
    adapter = runtime(engine)
    pin = adapter.prepare(original, approved).native_runtime_identity
    assert pin is not None
    if change == "wrong_credential":
        expected[0] = CREDENTIALS.for_instance(replace(original, instance_generation=2))

    assert adapter.probe_native_continuity(original, approved, pin) == (
        _SERVED_MODEL if change is None else None
    )
    bearer = "Bearer " + CREDENTIALS.for_instance(original)
    assert seen == ([bearer] if change == "invalid_alias" else [bearer, f"GET /v1/models {bearer}"])


def test_warmup_does_not_sign_ready_across_same_container_restart(
    tmp_path: Path, native_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    server, seen, _ = native_server
    approved = template(tmp_path, server.server_port, "/v1/audio/speech")
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest},
        addresses=("127.0.0.1",),
        started_at=_STARTED,
    )
    adapter = runtime(engine)
    run_warmup = adapter._run_warmup

    def restart_after_reply(*args: Any, **kwargs: Any) -> bool:
        completed = run_warmup(*args, **kwargs)
        engine.created[0].started_at = _RESTARTED
        return completed

    monkeypatch.setattr(adapter, "_run_warmup", restart_after_reply)
    pending = adapter.prepare(build_request(), approved)
    assert pending.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert pending.native_runtime_evidence is None
    assert pending.native_runtime_identity is None
    assert len(seen) == 1

    ready = adapter.inspect(build_request(), approved)
    assert ready is not None and ready.observed_instance_state is ObservedInstanceState.READY
    assert ready.native_runtime_identity is not None
    assert ready.native_runtime_identity.started_at == _RESTARTED
    assert len(seen) == 2


def test_warmup_restarts_its_attempt_count_when_the_container_process_changes(
    tmp_path: Path, native_server: Any
) -> None:
    server, seen, expected = native_server
    original = build_request(pool_id="tts-batch")
    expected[0] = CREDENTIALS.for_instance(original)
    approved = tts_model_template(tmp_path, server.server_port)
    warmup = approved.readiness.warmup
    assert warmup is not None
    approved = replace(
        approved, readiness=replace(approved.readiness, warmup=replace(warmup, attempts=2))
    )
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest},
        addresses=("127.0.0.1",),
        started_at=_STARTED,
    )
    adapter = runtime(engine)
    assert (
        adapter.prepare(original, approved).observed_instance_state
        is ObservedInstanceState.WARMING_UP
    )
    engine.created[0].started_at = _RESTARTED

    first_on_restarted_process = adapter.inspect(original, approved)
    assert first_on_restarted_process is not None
    assert first_on_restarted_process.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert first_on_restarted_process.native_runtime_identity is None
    ready = adapter.inspect(original, approved)
    assert ready is not None and ready.observed_instance_state is ObservedInstanceState.READY
    assert ready.native_runtime_identity is not None
    assert ready.native_runtime_identity.started_at == _RESTARTED
    assert len(seen) == 3


def test_missing_started_at_preserves_ready_without_signing_continuity(
    tmp_path: Path, native_server: Any
) -> None:
    server, seen, _ = native_server
    approved = template(tmp_path, server.server_port, "/v1/audio/speech")
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest}, addresses=("127.0.0.1",)
    )
    adapter = runtime(engine)
    prepared = adapter.prepare(build_request(), approved)
    assert prepared.observed_instance_state is ObservedInstanceState.READY
    assert prepared.native_runtime_evidence is not None
    assert prepared.native_runtime_identity is None
    assert adapter.native_identity(build_request(), approved) is None
    assert len(seen) == 1


@pytest.mark.parametrize(
    "drift", ["missing", "other_key", "duplicate", "argv", "image", "gateway_label"]
)
@pytest.mark.parametrize("path", ["/v1/audio/transcriptions", "/v1/audio/speech"])
def test_drift_or_unprotected_container_cannot_be_reused_as_ready_and_still_can_stop(
    tmp_path: Path,
    native_server: Any,
    drift: str,
    path: str,
) -> None:
    server, seen, _ = native_server
    approved = template(tmp_path, server.server_port, path)
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest}, addresses=("127.0.0.1",)
    )
    adapter = runtime(engine)
    adapter.prepare(build_request(), approved)
    container = engine.created[0]
    if drift == "missing":
        container.environment = ()
    elif drift == "other_key":
        container.environment = ("VLLM_API_KEY=" + "11" * 32,)
    elif drift == "duplicate":
        container.environment *= 2
    elif drift == "argv":
        container.command = ("--api-key", "synthetic-override")
    elif drift == "image":
        container.image_id = "sha256:" + "f" * 64
    else:
        container.labels["nexus.gateway-id"] = "gateway-other"
    observed = runtime(engine).prepare(build_request(), approved)
    assert observed.observed_instance_state is ObservedInstanceState.QUARANTINED
    assert observed.native_runtime_evidence is None
    assert observed.stop_evidence is None
    assert len(seen) == len(engine.created) == 1
    if drift != "gateway_label":
        stopped = adapter.stop(build_request(action=RuntimeActionKind.STOP), approved)
        assert stopped.stop_evidence is not None


def test_no_root_key_rejects_creation_before_any_daemon_mutation(tmp_path: Path) -> None:
    approved = template(tmp_path, 8000)
    engine = FakeDockerEngine(images={approved.image_reference: approved.image_digest})
    with pytest.raises(UnapprovedRuntimeTemplateError):
        runtime(engine, None).prepare(build_request(), approved)
    assert not engine.created


@pytest.mark.parametrize("path", ["/v1/audio/transcriptions", "/v1/audio/speech"])
def test_reused_ip_with_next_generation_native_key_cannot_complete_old_warmup(
    tmp_path: Path,
    native_server: Any,
    path: str,
) -> None:
    server, seen, expected = native_server
    approved = template(tmp_path, server.server_port, path)
    expected[0] = CREDENTIALS.for_instance(build_request(instance_generation=2))
    engine = FakeDockerEngine(
        images={approved.image_reference: approved.image_digest}, addresses=("127.0.0.1",)
    )
    observed = runtime(engine).prepare(build_request(), approved)
    assert observed.observed_instance_state is ObservedInstanceState.WARMING_UP
    assert observed.native_runtime_evidence is None
    assert observed.stop_evidence is None
    assert seen == ["Bearer " + CREDENTIALS.for_instance(build_request())]


@pytest.mark.parametrize(
    "argument",
    [
        "--api-key=override",
        "--api_key",
        "--api",
        "--api-key+",
        "--conf=x",
        "--config=x",
        "--root-path",
        "--middleware",
    ],
)
def test_template_cannot_override_or_bypass_native_authentication(
    tmp_path: Path,
    argument: str,
) -> None:
    with pytest.raises(ValueError, match="override native"):
        replace(template(tmp_path, 8000), command=(argument,))


@pytest.mark.parametrize("path", ["/v1/models", "/health", "/v1/audio/speech/"])
def test_native_auth_rejects_a_warmup_outside_the_supported_speech_paths(
    tmp_path: Path, path: str
) -> None:
    with pytest.raises(ValueError, match="warmup"):
        template(tmp_path, 8000, path)


def test_native_auth_still_requires_model_warmup_instead_of_health_only(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="warmup"):
        replace(
            template(tmp_path, 8000),
            readiness=ReadinessRule(ReadinessKind.HTTP_STATUS_OK, port=8000, path="/health"),
        )


def test_native_auth_keeps_approved_api_server_concurrency_configurable(tmp_path: Path) -> None:
    approved = replace(template(tmp_path, 8000), command=("--api-server-count", "2"))
    assert approved.engine_auth is EngineAuthKind.VLLM_API_KEY_V1
