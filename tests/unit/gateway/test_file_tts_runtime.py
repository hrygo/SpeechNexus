"""Default file-TTS composition, explicit bounds and lifecycle; no model or network."""

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from speechnexus_gateway.app import create_app
from speechnexus_gateway.file_speech_runtime import load_file_speech_configuration
from speechnexus_gateway.file_tts_runtime import load_file_tts_configuration
from speechnexus_gateway.settings import Settings
from tests.fake.file_asr_configuration import write_configuration
from tests.fake.file_tts_configuration import write_tts_configuration
from tests.unit.gateway.test_barrier_http import settings_for


def configured(tmp_path: Path, path: Path) -> Settings:
    return settings_for(
        tmp_path,
        file_tts_config_file=path,
        file_tts_object_access_key=SecretStr("synthetic-access"),
        file_tts_object_secret_key=SecretStr("synthetic-secret"),
    )


def test_valid_deployment_is_one_explicit_snapshot(tmp_path: Path) -> None:
    path, _ = write_tts_configuration(tmp_path / "deployment")
    configuration = load_file_tts_configuration(configured(tmp_path, path))

    assert configuration is not None
    assert configuration.policy.config_revision == "policy-tts"
    assert configuration.policy.sample_rate_hz == 24000
    assert configuration.builtin_voice_binding.voice_id == "voice-demo"
    assert configuration.builtin_voice_binding.voice_revision == "1"
    assert configuration.builtin_voice_binding.voice_revision_id == "voice-rev-1"
    assert configuration.builtin_voice_binding.native_speaker_id == "Vivian"
    assert configuration.worker.max_result_bytes == 1024 * 1024
    target = configuration.endpoint.execution_target
    assert target is not None
    assert target.pool_id == "tts-batch"
    assert target.binding_revision_id == "binding-tts"
    assert create_app(settings=configured(tmp_path, path)).state is not None


@pytest.mark.parametrize(
    "fault",
    [None, "separate-qualification", "no-realtime", "generation", "port", "speaker", "credential"],
)
async def test_shared_file_tts_requires_the_same_realtime_native_target(
    tmp_path: Path, fault: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    from speechnexus_gateway import file_tts_runtime
    from speechnexus_gateway.domain.submission import InvalidExecutionRequestError
    from speechnexus_gateway.domain.tts import RealtimeTtsExecutionTarget
    from speechnexus_gateway.infrastructure.vllm_tts import VllmTtsSynthesizer
    from tests.unit.gateway.test_file_tts_command import tts_request

    path, document = write_tts_configuration(
        tmp_path / "deployment",
        target=RealtimeTtsExecutionTarget(
            "node-1", "gateway-1", "tts-realtime", "instance-tts", 1, "binding-tts"
        ),
    )
    document["shared_realtime_slot"] = True
    document["tts_policy"]["engine_format"] = "pcm"
    path.write_text(json.dumps(document))
    realtime = tmp_path / "realtime.json"
    realtime.write_text(
        json.dumps(
            {
                "protocol": "realtime_tts_v1",
                "controlled_endpoint_file": document["controlled_endpoint_file"],
                "tts_policy": {**document["tts_policy"], "engine_format": "pcm"},
                "builtin_voice_binding": document["builtin_voice_binding"],
            }
        )
    )
    realtime.chmod(0o600)
    if fault in ("generation", "port", "credential"):
        alternate = tmp_path / "alternate.json"
        value = json.loads(
            await asyncio.to_thread(Path(document["controlled_endpoint_file"]).read_text)
        )
        if fault == "generation":
            value["target"]["instance_generation"] = 2
        elif fault == "port":
            value["port"] += 1
        else:
            value["bearer_token"] = "b" * 64
        alternate.write_text(json.dumps(value))
        alternate.chmod(0o600)
        realtime.write_text(
            json.dumps(
                {**json.loads(realtime.read_text()), "controlled_endpoint_file": str(alternate)}
            )
        )
    if fault == "speaker":
        raw = json.loads(realtime.read_text())
        raw["tts_policy"]["voice"] = "Serena"
        raw["builtin_voice_binding"]["native_speaker_id"] = "Serena"
        realtime.write_text(json.dumps(raw))
    if fault == "separate-qualification":
        raw = json.loads(realtime.read_text())
        raw["builtin_voice_binding"].update(
            voice_id="voice-demo-pcm", voice_revision="2", voice_revision_id="voice-pcm-rev-2"
        )
        realtime.write_text(json.dumps(raw))
    settings = configured(tmp_path, path).model_copy(
        update={"realtime_tts_config_file": None if fault == "no-realtime" else realtime}
    )
    if fault not in (None, "separate-qualification"):
        with pytest.raises(ValueError, match="same native target and builtin voice"):
            create_app(settings=settings)
        return

    assert create_app(settings=settings).state is not None
    file_tts = load_file_tts_configuration(settings)
    assert file_tts is not None
    request = tts_request()
    identity = replace(
        request.identity, pool_id="tts-realtime", gateway_id="gateway-1", host_node_id="node-1"
    )
    sent: list[httpx.Request] = []

    def native(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(
            200,
            headers={
                "content-type": "audio/pcm",
                "x-audio-sample-rate": "24000",
                "x-audio-channels": "1",
            },
            content=b"\x01\x00" * 2400,
        )

    monkeypatch.setattr(
        file_tts_runtime,
        "VllmTtsSynthesizer",
        partial(VllmTtsSynthesizer, transport=httpx.MockTransport(native)),
    )
    command = file_tts.execution()
    for wrong in (replace(identity, instance_generation=2), replace(identity, pool_id="tts-batch")):
        with pytest.raises(InvalidExecutionRequestError):
            command.validate_request(replace(request, identity=wrong))
    assert not sent
    result = await command.synthesize(replace(request, identity=identity), cancelled=lambda: False)
    assert result.duration_ms == 100
    assert len(sent) == 1 and sent[0].url.path == "/v1/audio/speech"
    assert sent[0].headers["authorization"] == "Bearer " + "a" * 64


@pytest.mark.parametrize(
    "change",
    [
        "unknown",
        "protocol",
        "legacy-protocol",
        "missing",
        "missing-voice-binding",
        "missing-voice-field",
        "extra-voice-field",
        "voice-speaker-mismatch",
        "implicit-policy",
        "extra-policy",
        "payload-bound",
        "pending-bound",
        "sample-rate",
        "task",
        "engine-format",
        "endpoint-node",
        "endpoint-pool",
        "public-storage",
        "bad-bucket",
        "endpoint-mode",
        "duplicate",
        "nonfinite",
    ],
)
def test_invalid_deployment_refuses_before_authority_or_network(
    tmp_path: Path, change: str
) -> None:
    path, document = write_tts_configuration(tmp_path / "deployment")
    if change == "unknown":
        document["unexpected"] = "synthetic-secret"
    elif change == "protocol":
        document["protocol"] = "future-v2"
    elif change == "legacy-protocol":
        document["protocol"] = "file_tts_v1"
    elif change == "missing":
        del document["worker_limits"]
    elif change == "missing-voice-binding":
        del document["builtin_voice_binding"]
    elif change == "missing-voice-field":
        del document["builtin_voice_binding"]["voice_revision_id"]
    elif change == "extra-voice-field":
        document["builtin_voice_binding"]["qualification"] = "passed"
    elif change == "voice-speaker-mismatch":
        document["builtin_voice_binding"]["native_speaker_id"] = "Serena"
    elif change == "implicit-policy":
        document["tts_policy"].pop("voice")
    elif change == "extra-policy":
        document["tts_policy"]["vendor_default"] = 1
    elif change == "payload-bound":
        document["worker_limits"]["max_result_bytes"] = 1023
    elif change == "pending-bound":
        document["worker_limits"]["max_pending"] = 65
    elif change == "sample-rate":
        document["tts_policy"]["sample_rate_hz"] = 8000
    elif change == "task":
        document["tts_policy"]["task"] = "Base"
    elif change == "engine-format":
        document["tts_policy"]["engine_format"] = "mp3"
    elif change.startswith("endpoint-") and change != "endpoint-mode":
        endpoint = Path(document["controlled_endpoint_file"])
        value = json.loads(endpoint.read_text())
        key, replacement = {
            "endpoint-node": ("host_node_id", "node-other"),
            "endpoint-pool": ("pool_id", "asr-batch"),
        }[change]
        value["target"][key] = replacement
        endpoint.write_text(json.dumps(value))
    elif change == "endpoint-mode":
        Path(document["controlled_endpoint_file"]).chmod(0o644)
    elif change == "public-storage":
        document["objects"]["endpoint"] = "https://8.8.8.8"
    elif change == "bad-bucket":
        document["objects"]["result_bucket"] = "INVALID"
    elif change == "nonfinite":
        document["tts_policy"]["speed"] = float("nan")
    payload = json.dumps(document)
    if change == "duplicate":
        payload = payload[:-1] + ', "protocol": "file_tts_v2"}'
    path.write_text(payload)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="invalid gateway file TTS configuration"):
        load_file_tts_configuration(configured(tmp_path, path))


@pytest.mark.parametrize(
    "field,value",
    [
        ("voice_id", ""),
        ("voice_id", "voice invalid"),
        ("voice_revision_id", ""),
        ("voice_revision_id", "X" * 129),
        ("voice_revision", "0"),
        ("voice_revision", "01"),
        ("voice_revision", "1" * 20),
        ("voice_revision", True),
        ("voice_revision", 1),
        ("native_speaker_id", ""),
        ("native_speaker_id", "vivian"),
    ],
)
def test_invalid_voice_binding_cannot_activate(tmp_path: Path, field: str, value: Any) -> None:
    path, document = write_tts_configuration(tmp_path / "deployment")
    document["builtin_voice_binding"][field] = value
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="invalid gateway file TTS configuration"):
        load_file_tts_configuration(configured(tmp_path, path))


@pytest.mark.parametrize(
    "override",
    [
        {
            "file_tts_config_file": Path("/private/unused"),
            "file_tts_object_access_key": SecretStr("synthetic-access"),
            "file_tts_object_secret_key": SecretStr("synthetic-secret"),
        },
        {
            "file_tts_config_file": Path("relative.json"),
            "file_tts_object_access_key": SecretStr("synthetic-access"),
            "file_tts_object_secret_key": SecretStr("synthetic-secret"),
        },
    ],
)
def test_settings_require_complete_owned_configuration(
    tmp_path: Path, override: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        Settings(
            control_database_url=SecretStr("postgresql://unused@127.0.0.1/unused"),
            component_token=SecretStr("synthetic-token"),
            ingress_lock_directory=tmp_path,
            **override,
        )


def test_configured_deployment_cannot_be_mixed_with_an_injected_factory(
    tmp_path: Path,
) -> None:
    path, _ = write_tts_configuration(tmp_path / "deployment")
    settings = configured(tmp_path, path)
    with pytest.raises(ValueError, match="cannot be mixed"):
        create_app(
            settings=settings,
            file_execution_factory=lambda *_: None,  # type: ignore[arg-type]
        )


def test_absent_configuration_does_not_create_a_lane(tmp_path: Path) -> None:
    assert load_file_tts_configuration(settings_for(tmp_path)) is None


def test_asr_and_tts_share_one_persisted_file_worker(tmp_path: Path) -> None:
    asr_path, _ = write_configuration(tmp_path / "asr")
    tts_path, tts_document = write_tts_configuration(tmp_path / "tts")
    settings = settings_for(
        tmp_path,
        file_asr_config_file=asr_path,
        file_asr_object_access_key=SecretStr("synthetic-access"),
        file_asr_object_secret_key=SecretStr("synthetic-secret"),
        file_tts_config_file=tts_path,
        file_tts_object_access_key=SecretStr("synthetic-access"),
        file_tts_object_secret_key=SecretStr("synthetic-secret"),
    )
    configuration = load_file_speech_configuration(settings)
    assert configuration is not None
    assert configuration.asr is not None and configuration.tts is not None
    assert configuration.limits.max_command_bytes == 16384

    tts_document["worker_limits"]["max_pending"] = 2
    tts_path.write_text(json.dumps(tts_document))
    with pytest.raises(ValueError, match="share command, pending and shutdown limits"):
        load_file_speech_configuration(settings)
