"""The approved-template file is deployment configuration, not request input."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from tests.fake.controller import build_template

from speechnexus_node_controller.domain.intents import (
    InvalidRuntimeRequestError,
    MemoryArchitecture,
)
from speechnexus_node_controller.domain.native_evidence import template_digest
from speechnexus_node_controller.domain.templates import EngineAuthKind, ReadinessKind
from speechnexus_node_controller.infrastructure.template_config import (
    load_approved_templates,
)


def _template(**overrides: Any) -> dict[str, Any]:
    template: dict[str, Any] = {
        "template_id": "template-qwen3-asr-0p6b",
        "image_reference": "local/synthetic-engine:0.1.0",
        "image_digest": "sha256:" + "c" * 64,
        "memory_architecture": "unified_memory",
        "allowed_pool_ids": ["asr-batch"],
        "max_peak_memory_bytes": 16 * 1024**3,
        "container_memory_limit_bytes": 1024**3,
        "readiness": {"kind": "tcp_port_accepting", "port": 8000},
        "command": ["python", "-m", "http.server", "8000"],
        "gpu_device_count": 0,
        "read_only_binds": [{"source": "/srv/artifacts", "target": "/artifacts"}],
    }
    template.update(overrides)
    return template


def _write(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = tmp_path / "approved-templates.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_an_approved_template_file_loads_into_the_registry(tmp_path: Path) -> None:
    templates = load_approved_templates(_write(tmp_path, {"templates": [_template()]}))

    assert len(templates) == 1
    template = templates[0]
    assert template.template_id == "template-qwen3-asr-0p6b"
    assert template.memory_architecture is MemoryArchitecture.UNIFIED_MEMORY
    assert template.readiness.kind is ReadinessKind.TCP_PORT_ACCEPTING
    assert template.readiness.port == 8000
    assert template.command == ("python", "-m", "http.server", "8000")
    assert template.container_memory_limit_bytes == 1024**3
    assert template.read_only_binds[0].target == "/artifacts"


def test_approved_cpu_limit_is_loaded_and_pins_the_native_template(tmp_path: Path) -> None:
    (first, second) = load_approved_templates(
        _write(
            tmp_path,
            {
                "templates": [
                    _template(initial_cpu_limit_millicores=400),
                    _template(initial_cpu_limit_millicores=500),
                ]
            },
        )
    )

    assert first.initial_cpu_limit_millicores == 400
    assert second.initial_cpu_limit_millicores == 500
    assert template_digest(first) != template_digest(second)


def test_legacy_template_retains_its_native_evidence_digest() -> None:
    frozen = "sha256:b7413c26aa1f76ba208e11fccef7e54c78be7e6b09b438c6871a335cb2dd1c24"
    assert template_digest(build_template()) == frozen


@pytest.mark.parametrize(
    "document",
    [
        {"templates": []},
        {"templates": [{}]},
        {"templates": [_template(unexpected="field")]},
        {"templates": [_template(image_digest="not-a-digest")]},
        {"templates": [_template(readiness={"kind": "tcp_port_accepting"})]},
        {"templates": [_template(readiness={"kind": "process_running", "port": 8000})]},
        {"templates": [_template(allowed_pool_ids=[])]},
        {"templates": [_template(gpu_device_count=-1)]},
        {"templates": [_template(max_peak_memory_bytes=0)]},
        {"templates": [_template(initial_cpu_limit_millicores=9)]},
        {"templates": [_template(initial_cpu_limit_millicores="400")]},
        {"templates": [_template(container_memory_limit_bytes=0)]},
        {"templates": [_template(container_memory_limit_bytes=-1)]},
        {"templates": [_template(container_memory_limit_bytes=5 * 1024**2)]},
        {"templates": [_template(container_memory_limit_bytes=17 * 1024**3)]},
        {"templates": [_template(container_memory_limit_bytes="1073741824")]},
        {"templates": [_template(container_memory_limit_bytes=True)]},
        {"templates": [_template(network_name="host")]},
        {"templates": [_template(network_name="container:other")]},
        {"templates": [_template(network_name="bridge")]},
        {"templates": [_template(readiness={"kind": "http_status_ok", "port": 8000})]},
        {"templates": [_template(readiness={"kind": "process_running", "path": "/health"})]},
        {"templates": [_template()], "unexpected": "field"},
    ],
)
def test_a_template_file_that_could_widen_what_runs_is_refused(
    tmp_path: Path, document: dict[str, Any]
) -> None:
    with pytest.raises((ValidationError, ValueError, InvalidRuntimeRequestError)):
        load_approved_templates(_write(tmp_path, document))


@pytest.mark.parametrize(
    "path",
    [
        "http://other/health",
        "//other/health",
        "/health?url=other",
        "/health#other",
        "/../health",
        "/%2fother",
        "/health\\other",
        "/health\n",
        "/" + "a" * 256,
    ],
)
def test_http_readiness_refuses_endpoints_outside_a_fixed_container_path(
    tmp_path: Path, path: str
) -> None:
    with pytest.raises(ValueError, match="fixed absolute health path"):
        load_approved_templates(
            _write(
                tmp_path,
                {
                    "templates": [
                        _template(readiness={"kind": "http_status_ok", "port": 8000, "path": path})
                    ]
                },
            )
        )


def test_http_template_loads_without_changing_existing_readiness_kinds(tmp_path: Path) -> None:
    template = load_approved_templates(
        _write(
            tmp_path,
            {
                "templates": [
                    _template(readiness={"kind": "http_status_ok", "port": 8000, "path": "/health"})
                ]
            },
        )
    )[0]
    assert template.readiness.kind is ReadinessKind.HTTP_STATUS_OK
    assert template.readiness.path == "/health"


def test_legacy_template_cannot_silently_keep_unlimited_container_memory(tmp_path: Path) -> None:
    legacy = _template()
    del legacy["container_memory_limit_bytes"]
    with pytest.raises(ValidationError, match="container_memory_limit_bytes"):
        load_approved_templates(_write(tmp_path, {"templates": [legacy]}))


def _warmup_readiness(**overrides: Any) -> dict[str, Any]:
    readiness: dict[str, Any] = {
        "kind": "http_warmup_ok",
        "port": 8000,
        "warmup": {
            "path": "/v1/audio/transcriptions",
            "content_type": "application/octet-stream",
            "body_path": "/srv/artifacts/warmup.bin",
            "body_sha256": "sha256:" + "a" * 64,
            "attempts": 2,
            "timeout_seconds": 90,
            "max_response_bytes": 65536,
        },
    }
    readiness.update(overrides)
    return readiness


def test_a_warmup_template_loads_its_bounded_request(tmp_path: Path) -> None:
    templates = load_approved_templates(
        _write(tmp_path, {"templates": [_template(readiness=_warmup_readiness())]})
    )

    readiness = templates[0].readiness
    assert readiness.kind is ReadinessKind.HTTP_WARMUP_OK
    assert readiness.path is None
    assert readiness.warmup is not None
    assert readiness.warmup.path == "/v1/audio/transcriptions"
    assert readiness.warmup.body_path == "/srv/artifacts/warmup.bin"
    assert readiness.warmup.body_sha256 == "sha256:" + "a" * 64
    assert readiness.warmup.attempts == 2
    assert readiness.warmup.timeout_seconds == 90
    assert readiness.warmup.max_response_bytes == 65536


@pytest.mark.parametrize("path", ["/v1/audio/transcriptions", "/v1/audio/speech"])
def test_deployed_template_file_preserves_native_auth_opt_in(tmp_path: Path, path: str) -> None:
    readiness = _warmup_readiness()
    readiness["warmup"]["path"] = path
    templates = load_approved_templates(
        _write(
            tmp_path,
            {"templates": [_template(readiness=readiness, engine_auth="vllm_api_key_v1")]},
        )
    )
    assert templates[0].engine_auth is EngineAuthKind.VLLM_API_KEY_V1


@pytest.mark.parametrize("key", [None, "synthetic-invalid-root-key"])
def test_default_controller_refuses_native_template_without_valid_key_before_daemon_or_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    key: str | None,
) -> None:
    from speechnexus_node_controller import app as controller_app
    from speechnexus_node_controller.settings import Settings

    path = _write(
        tmp_path,
        {"templates": [_template(readiness=_warmup_readiness(), engine_auth="vllm_api_key_v1")]},
    )

    def unexpected(**kwargs: Any) -> None:
        pytest.fail("invalid authentication config must fail before constructing the daemon client")

    monkeypatch.setattr(controller_app, "DockerApi", unexpected)
    settings = Settings(
        component_token=SecretStr("synthetic-component-token"),
        engine_auth_root_key=SecretStr(key) if key is not None else None,
        approved_templates_file=path,
        intent_store_path=tmp_path / "must-not-create.sqlite",
    )
    with pytest.raises(ValueError, match="authentication"):
        controller_app.create_app(settings=settings)
    assert settings.intent_store_path is not None
    assert not settings.intent_store_path.exists()


@pytest.mark.parametrize(
    ("readiness", "message"),
    [
        (
            _warmup_readiness(warmup=None),
            "http_warmup_ok requires a declared warmup request",
        ),
        (
            _warmup_readiness(kind="http_status_ok", path="/health"),
            "only http_warmup_ok readiness carries a warmup request",
        ),
        (
            _warmup_readiness(
                warmup={
                    "path": "/v1/audio/transcriptions",
                    "content_type": "application/octet-stream",
                    "body_path": "/srv/artifacts/warmup.bin",
                    "body_sha256": "sha256:short",
                }
            ),
            "warmup body requires a sha256 digest",
        ),
        (
            _warmup_readiness(
                warmup={
                    "path": "/v1/audio/transcriptions",
                    "content_type": "application/octet-stream",
                    "body_path": "/srv/artifacts/warmup.bin",
                    "body_sha256": "sha256:" + "a" * 64,
                    "attempts": 0,
                }
            ),
            "greater than or equal to 1",
        ),
    ],
)
def test_a_warmup_template_that_widens_the_contract_is_refused(
    tmp_path: Path, readiness: dict[str, Any], message: str
) -> None:
    with pytest.raises((ValueError, ValidationError), match=message):
        load_approved_templates(_write(tmp_path, {"templates": [_template(readiness=readiness)]}))


def test_a_launch_environment_and_variant_slot_load(tmp_path: Path) -> None:
    templates = load_approved_templates(
        _write(
            tmp_path,
            {
                "templates": [
                    _template(
                        environment={
                            "VLLM_USE_V2_MODEL_RUNNER": "0",
                            "HUMMING_DISABLE_PARALLEL_BUILD": "1",
                        },
                        variant_slot="tts-variant",
                    )
                ]
            },
        )
    )

    template = templates[0]
    assert template.environment == (
        ("VLLM_USE_V2_MODEL_RUNNER", "0"),
        ("HUMMING_DISABLE_PARALLEL_BUILD", "1"),
    )
    assert template.variant_slot == "tts-variant"


@pytest.mark.parametrize(
    "overrides",
    [
        {"environment": {"VLLM_API_KEY": "override"}},
        {"environment": {"VLLM_API_KEY_X": "override"}},
        {"environment": {"lowercase": "1"}},
        {"environment": {"NAME": ""}},
        {"environment": {"NAME": "line\nbreak"}},
        {"variant_slot": "TTS Variant"},
        {"variant_slot": ""},
    ],
)
def test_a_template_cannot_widen_its_launch_identity(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    with pytest.raises((ValueError, ValidationError)):
        load_approved_templates(_write(tmp_path, {"templates": [_template(**overrides)]}))


def test_the_deployed_voice_design_template_example_loads(tmp_path: Path) -> None:
    example = (
        Path(__file__).resolve().parents[3]
        / "deploy/engines/file-voice-design/template.example.json"
    )
    templates = load_approved_templates(
        _write(tmp_path, {"templates": [json.loads(example.read_text())]})
    )

    template = templates[0]
    assert template.variant_slot == "tts-variant"
    assert template.engine_auth is EngineAuthKind.VLLM_API_KEY_V1
    assert template.readiness.kind is ReadinessKind.HTTP_WARMUP_OK
    assert template.environment == (
        ("VLLM_USE_V2_MODEL_RUNNER", "0"),
        ("HUMMING_DISABLE_PARALLEL_BUILD", "1"),
    )
    assert template.readiness.warmup is not None
    assert template.readiness.warmup.path == "/v1/audio/speech"


@pytest.mark.parametrize("pool", ["tts-batch", "tts-realtime", "voice-creation"])
def test_a_resident_tts_template_must_declare_its_variant_slot(tmp_path: Path, pool: str) -> None:
    document = {"templates": [_template(allowed_pool_ids=[pool])]}

    with pytest.raises((ValueError, ValidationError)):
        load_approved_templates(_write(tmp_path, document))


def test_the_deployed_customvoice_and_voice_design_templates_share_one_slot(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[3] / "deploy" / "engines"

    def load(directory: str) -> Any:
        path = root / directory / "template.example.json"
        return load_approved_templates(
            _write(tmp_path, {"templates": [json.loads(path.read_text())]})
        )[0]

    customvoice = load("file-tts-customvoice")
    voice_design = load("file-voice-design")
    voice_clone = load("file-voice-clone")

    assert customvoice.variant_slot == voice_design.variant_slot == "tts-variant"
    assert voice_clone.variant_slot == "tts-variant"
    assert customvoice.variant_slot is not None
    assert customvoice.allowed_pool_ids == frozenset({"tts-batch"})
    assert voice_design.allowed_pool_ids == frozenset({"voice-creation"})
    assert voice_clone.allowed_pool_ids == frozenset({"voice-creation"})
    assert customvoice.environment == voice_design.environment == voice_clone.environment


def test_the_deployed_voice_clone_template_pins_a_real_base_warmup(tmp_path: Path) -> None:
    directory = Path(__file__).resolve().parents[3] / "deploy" / "engines" / "file-voice-clone"
    template = load_approved_templates(
        _write(
            tmp_path, {"templates": [json.loads((directory / "template.example.json").read_text())]}
        )
    )[0]

    assert template.readiness.kind is ReadinessKind.HTTP_WARMUP_OK
    assert template.readiness.warmup is not None
    assert template.readiness.warmup.path == "/v1/audio/speech"
    assert template.command is not None
    # #1075: the Base task is selected by the checkpoint, not by argv. `--omni` is
    # what routes the argv to the omni parser; without it the entry point hands the
    # command to upstream vLLM, which rejects the TTS task flags outright.
    assert "--omni" in template.command
    assert "--task-type" not in template.command
    assert template.command[template.command.index("--gpu-memory-utilization") + 1] == "0.08"
    assert template.engine_auth is EngineAuthKind.VLLM_API_KEY_V1

    body = (directory / "warmup-request.json").read_bytes()
    expected = "sha256:" + hashlib.sha256(body).hexdigest()
    assert template.readiness.warmup.body_sha256 == expected
    document = json.loads(body)
    assert document["task_type"] == "Base"
    assert document["ref_audio"].startswith("data:audio/wav;base64,")
    assert document["ref_text"] and document["input"]
    assert "x_vector_only_mode" not in document
    assert (directory / "warmup-reference.wav").is_file()


def test_a_declared_load_budget_reaches_the_registry(tmp_path: Path) -> None:
    """#1250: the budget that bounds a cold load is a fact about the model.

    It has to survive the file → registry trip, otherwise the driver silently
    falls back to the deployment default and reports ordinary loading as an
    exceeded budget again.
    """
    templates = load_approved_templates(
        _write(tmp_path, {"templates": [_template(load_budget_seconds=600)]})
    )

    assert templates[0].load_budget_seconds == 600
    assert (
        load_approved_templates(_write(tmp_path, {"templates": [_template()]}))[
            0
        ].load_budget_seconds
        is None
    )


@pytest.mark.parametrize("budget", [0, -1, 3601, 100_000])
def test_a_load_budget_outside_the_bounded_range_is_refused(tmp_path: Path, budget: int) -> None:
    with pytest.raises((ValidationError, ValueError)):
        load_approved_templates(
            _write(tmp_path, {"templates": [_template(load_budget_seconds=budget)]})
        )


def test_the_domain_refuses_a_load_budget_the_file_model_would_let_through() -> None:
    """The registry is a public entry point too, not only the JSON file."""
    with pytest.raises(ValueError, match="load budget"):
        build_template(load_budget_seconds=0)
    with pytest.raises(ValueError, match="load budget"):
        build_template(load_budget_seconds=3601)
