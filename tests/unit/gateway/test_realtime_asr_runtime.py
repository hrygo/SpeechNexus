"""Realtime ASR only accepts its own private, exact native execution target."""

import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from speechnexus_gateway.domain.asr import AsrCallError, AsrFailure, RealtimeAsrExecutionTarget
from speechnexus_gateway.infrastructure.vllm_asr import (
    VllmAsrRecognizer,
    load_controlled_asr_endpoint,
)
from speechnexus_gateway.realtime_asr_runtime import load_realtime_asr_configuration
from speechnexus_gateway.settings import Settings
from tests.unit.gateway.test_vllm_asr import AUDIO, POLICY, response_bytes

ENGINE_TOKEN = "a1" * 32
TARGET = {
    "host_node_id": "node-1",
    "gateway_id": "gateway-1",
    "pool_id": "asr-realtime",
    "instance_id": "realtime-1",
    "instance_generation": 3,
    "binding_revision_id": "binding-realtime-1",
}


def _descriptor() -> dict[str, Any]:
    return {
        "protocol": "vllm_api_key_v1",
        "target": dict(TARGET),
        "address": "127.0.0.1",
        "port": 18190,
        "served_model": "synthetic-asr",
        "bearer_token": ENGINE_TOKEN,
    }


def _write(path: Path, document: dict[str, Any]) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    path.chmod(0o600)
    return path


def _settings(tmp_path: Path, endpoint_file: Path | None = None) -> Settings:
    return Settings(
        control_database_url=SecretStr("postgresql://unused@127.0.0.1/unused"),
        component_token=SecretStr("synthetic-gateway-token"),
        node_id="node-1",
        gateway_id="gateway-1",
        ingress_lock_directory=tmp_path,
        realtime_asr_endpoint_file=endpoint_file,
    )


def test_realtime_native_endpoint_requires_explicit_opt_in(tmp_path: Path) -> None:
    _write(tmp_path / "realtime.json", _descriptor())
    assert load_realtime_asr_configuration(_settings(tmp_path)) is None


def test_same_descriptor_is_realtime_only_and_keeps_strict_correlation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", raising=False)
    path = _write(tmp_path / "realtime.json", _descriptor())
    endpoint = load_realtime_asr_configuration(_settings(tmp_path, path))
    assert endpoint is not None
    assert endpoint.base_url == "http://127.0.0.1:18190"
    assert endpoint.require_correlation_echo is True
    assert endpoint.bearer_token == ENGINE_TOKEN
    assert ENGINE_TOKEN not in repr(endpoint)

    target = RealtimeAsrExecutionTarget(
        host_node_id="node-1",
        gateway_id="gateway-1",
        pool_id="asr-realtime",
        instance_id="realtime-1",
        instance_generation=3,
        binding_revision_id="binding-realtime-1",
    )
    recognizer = VllmAsrRecognizer(endpoint)
    recognizer.validate_execution_target(target)
    for change in (
        {"host_node_id": "node-other"},
        {"gateway_id": "gateway-other"},
        {"instance_id": "instance-other"},
        {"instance_generation": 4},
        {"binding_revision_id": "binding-other"},
    ):
        with pytest.raises(ValueError, match="does not match the admitted target"):
            recognizer.validate_execution_target(replace(target, **change))
    with pytest.raises(ValueError, match="invalid private controlled ASR deployment descriptor"):
        load_controlled_asr_endpoint(path)


@pytest.mark.parametrize("echo_request_id", [True, False])
async def test_loaded_endpoint_applies_generation_auth_and_request_correlation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, echo_request_id: bool
) -> None:
    monkeypatch.delenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", raising=False)
    path = _write(tmp_path / "realtime.json", _descriptor())
    endpoint = load_realtime_asr_configuration(_settings(tmp_path, path))
    assert endpoint is not None

    def native(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://127.0.0.1:18190/v1/audio/transcriptions"
        assert request.headers["authorization"] == f"Bearer {ENGINE_TOKEN}"
        assert request.headers["x-request-id"] == AUDIO.request_id
        headers = {"content-type": "text/event-stream"}
        if echo_request_id:
            headers["x-request-id"] = AUDIO.request_id
        return httpx.Response(200, headers=headers, content=response_bytes(text="synthetic"))

    recognizer = VllmAsrRecognizer(endpoint, transport=httpx.MockTransport(native))
    if echo_request_id:
        result = await recognizer.transcribe(AUDIO, POLICY, cancelled=lambda: False)
        assert result.text == "synthetic"
    else:
        with pytest.raises(AsrCallError) as failure:
            await recognizer.transcribe(AUDIO, POLICY, cancelled=lambda: False)
        assert failure.value.code is AsrFailure.RESPONSE_INVALID


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("host_node_id", "node-other"),
        ("gateway_id", "gateway-other"),
        ("pool_id", "asr-batch"),
        ("instance_generation", True),
        ("foreign_target_field", "unused"),
    ],
)
def test_invalid_or_foreign_realtime_target_is_rejected(
    tmp_path: Path, field: str, value: object
) -> None:
    descriptor = _descriptor()
    descriptor["target"][field] = value
    path = _write(tmp_path / "realtime.json", descriptor)
    with pytest.raises(ValueError, match="invalid gateway realtime ASR endpoint configuration"):
        load_realtime_asr_configuration(_settings(tmp_path, path))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("address", "198.51.100.45"),
        ("bearer_token", "synthetic-invalid-credential"),
        ("protocol", "future_protocol"),
        ("require_correlation_echo", False),
    ],
)
def test_invalid_endpoint_data_is_rejected_without_exposing_contents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    monkeypatch.delenv("SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES", raising=False)
    path = _write(tmp_path / "realtime.json", _descriptor() | {field: value})
    with pytest.raises(ValueError) as failure:
        load_realtime_asr_configuration(_settings(tmp_path, path))
    assert str(failure.value) == (
        "invalid gateway realtime ASR endpoint configuration; "
        "check SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE"
    )
    assert failure.value.__suppress_context__


@pytest.mark.parametrize("drift", ["mode", "owner", "symlink", "size", "duplicate"])
def test_realtime_descriptor_requires_bounded_private_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    descriptor = _descriptor()
    path = _write(tmp_path / "realtime.json", descriptor)
    if drift == "mode":
        path.chmod(0o640)
    elif drift == "owner":
        other_uid = path.stat().st_uid + 1
        monkeypatch.setattr(os, "getuid", lambda: other_uid)
    elif drift == "symlink":
        link = tmp_path / "link.json"
        link.symlink_to(path)
        path = link
    elif drift == "size":
        path.write_text(" " * 16385, encoding="utf-8")
    else:
        path.write_text(json.dumps(descriptor)[:-1] + ', "port": 8001}', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid gateway realtime ASR endpoint configuration"):
        load_realtime_asr_configuration(_settings(tmp_path, path))
