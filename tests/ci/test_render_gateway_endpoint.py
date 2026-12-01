"""Step 1: the gateway endpoint's address pair comes from the rendered values.

Two properties are load-bearing and are both injected in this file:

* the pair is derived, not hand-typed -- changing ``ENGINE_ADDRESS`` or the shim's
  listen port in the rendered values changes what ``--check`` expects, and a file
  that disagrees exits non-zero; and
* an address outside the deployment's allowed set refuses at load, naming the value
  and the permitted set, so a Pod IP in the endpoint file is a startup failure
  rather than a silently re-pointed engine path.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/cluster/render-gateway-endpoint.py"
sys.path.insert(0, str(ROOT / "execution-gateway/src"))

from speechnexus_gateway.infrastructure.private_engine_endpoint import (  # noqa: E402
    ENGINE_ALLOWED_ADDRESSES_ENV,
    PrivateEngineEndpoint,
    allowed_engine_addresses,
    require_allowed_engine_address,
)

DOCUMENT = {
    "protocol": "vllm_api_key_v1",
    "target": {
        "host_node_id": "node-megacube-1",
        "gateway_id": "gateway-megacube-1",
        "pool_id": "asr-batch",
        "instance_id": "instance-asr-1",
        "instance_generation": 11,
        "binding_revision_id": "mbrev-0123456789abcdef0123456789abcdef",
    },
    "address": "127.0.0.1",
    "port": 18190,
    "served_model": "qwen3-asr-1.7b",
    "bearer_token": "synthetic-token-0001",
}


def _values(tmp_path: Path, **overrides: str) -> Path:
    lines = [
        "# rendered values",
        "PYTHON_IMAGE=speechnexus-python:test",
        "ENGINE_ADDRESS=10.43.25.107:18190",
    ]
    lines += [f"{key}={value}" for key, value in overrides.items()]
    path = tmp_path / "compute.env"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _document(tmp_path: Path, **overrides: object) -> Path:
    path = tmp_path / "gateway-file-asr-endpoint.json"
    path.write_text(json.dumps({**DOCUMENT, **overrides}), encoding="utf-8")
    return path


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments], capture_output=True, text=True, check=False
    )


def test_shim_mode_writes_the_rendered_loopback_pair(tmp_path: Path) -> None:
    values = _values(tmp_path)
    document = _document(tmp_path)

    result = _run("--mode", "shim", "--file", str(document), "--values", str(values))

    assert result.returncode == 0, result.stderr
    written = json.loads(document.read_text(encoding="utf-8"))
    assert (written["address"], written["port"]) == ("127.0.0.1", 18190)
    assert written["target"] == DOCUMENT["target"]
    assert written["bearer_token"] == DOCUMENT["bearer_token"]
    assert oct(document.stat().st_mode & 0o777) == "0o600"


def test_shim_mode_follows_the_rendered_listen_port(tmp_path: Path) -> None:
    values = _values(tmp_path, SPEECHNEXUS_ENGINE_SHIM_LISTEN_PORT="28190")
    document = _document(tmp_path)

    assert _run("--mode", "shim", "--file", str(document), "--values", str(values)).returncode == 0
    assert json.loads(document.read_text(encoding="utf-8"))["port"] == 28190


def test_direct_mode_names_the_service_address(tmp_path: Path) -> None:
    values = _values(tmp_path, ENGINE_ADDRESS="10.43.25.107:18190")
    document = _document(tmp_path)

    assert (
        _run("--mode", "direct", "--file", str(document), "--values", str(values)).returncode == 0
    )
    written = json.loads(document.read_text(encoding="utf-8"))
    assert (written["address"], written["port"]) == ("10.43.25.107", 18190)


def test_direct_mode_without_the_rendered_value_refuses(tmp_path: Path) -> None:
    values = tmp_path / "compute.env"
    values.write_text("PYTHON_IMAGE=speechnexus-python:test\n", encoding="utf-8")
    document = _document(tmp_path)

    result = _run("--mode", "direct", "--file", str(document), "--values", str(values))

    assert result.returncode == 2
    assert "ENGINE_ADDRESS" in result.stderr


@pytest.mark.parametrize(
    "address,port",
    [("10.42.7.9", 18190), ("127.0.0.1", 18191), ("engine-asr-1", 18190)],
)
def test_check_reports_drift_and_never_writes(tmp_path: Path, address: str, port: int) -> None:
    values = _values(tmp_path)
    document = _document(tmp_path, address=address, port=port)
    before = document.read_text(encoding="utf-8")

    result = _run("--mode", "shim", "--check", "--file", str(document), "--values", str(values))

    assert result.returncode == 1
    assert document.read_text(encoding="utf-8") == before
    assert "declared" in result.stderr


def test_check_agrees_after_rendering(tmp_path: Path) -> None:
    values = _values(tmp_path)
    document = _document(tmp_path)
    assert _run("--mode", "shim", "--file", str(document), "--values", str(values)).returncode == 0

    result = _run("--mode", "shim", "--check", "--file", str(document), "--values", str(values))

    assert result.returncode == 0
    assert "matches" in result.stdout


def test_undeclared_allowlist_is_the_loopback_hop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENGINE_ALLOWED_ADDRESSES_ENV, raising=False)

    assert allowed_engine_addresses() == frozenset({"127.0.0.1", "::1"})
    require_allowed_engine_address("127.0.0.1")
    with pytest.raises(ValueError) as caught:
        require_allowed_engine_address("10.42.7.9")
    assert "10.42.7.9" in str(caught.value) and "127.0.0.1" in str(caught.value)


def test_a_pod_ip_in_the_endpoint_file_refuses_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENGINE_ALLOWED_ADDRESSES_ENV, raising=False)

    with pytest.raises(ValueError) as caught:
        PrivateEngineEndpoint(
            address="10.42.7.9",
            port=18190,
            served_model="qwen3-asr-1.7b",
            binding_revision_id="mbrev-0123456789abcdef0123456789abcdef",
            bearer_token="synthetic-token-0001",
        )

    message = str(caught.value)
    assert "10.42.7.9" in message
    assert ENGINE_ALLOWED_ADDRESSES_ENV in message


def test_a_declared_address_is_admitted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENGINE_ALLOWED_ADDRESSES_ENV, "127.0.0.1,10.43.25.107")

    endpoint = PrivateEngineEndpoint(
        address="10.43.25.107",
        port=18190,
        served_model="qwen3-asr-1.7b",
        binding_revision_id="mbrev-0123456789abcdef0123456789abcdef",
        bearer_token="synthetic-token-0001",
    )

    assert endpoint.base_url == "http://10.43.25.107:18190"
    with pytest.raises(ValueError):
        PrivateEngineEndpoint(
            address="10.42.7.9",
            port=18190,
            served_model="qwen3-asr-1.7b",
            binding_revision_id="mbrev-0123456789abcdef0123456789abcdef",
            bearer_token="synthetic-token-0001",
        )
