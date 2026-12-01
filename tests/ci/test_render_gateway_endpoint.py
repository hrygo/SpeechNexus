"""The gateway endpoint's address pair is derived from the rendered value.

``gateway-file-asr-endpoint.json`` carries two kinds of fact: the target identity comes
from the ledger (``render-endpoint.py``), and the address pair is a *deployment* fact.
Before this check the pair was whatever the last operator typed, so a re-rendered
deployment could leave the gateway dialling a stale hop while every other file agreed.

This file proves the derivation and the shim's narrowing. It imports nothing from the
project (the guard job runs it without installed dependencies) and only calls the two
scripts as programs; the gateway-side allowlist lives in
``tests/unit/gateway/test_engine_allowed_addresses.py`` where project imports exist.

Mutations that must turn it red:

- reading ``ENGINE_ADDRESS`` in shim mode, or the shim pair in direct mode: the two
  mode cases then write the other address and fail;
- dropping the ``--check`` comparison: the drift case then exits 0 and fails;
- dropping the self-forward refusal: the shim case then starts on a recursive target.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/cluster/render-gateway-endpoint.py"
SHIM = ROOT / "deploy/cluster/compute/engine-port-shim.py"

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


def _shim_module() -> types.ModuleType:
    spec = importlib.util.spec_from_file_location("engine_port_shim", SHIM)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RenderGatewayEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp())
        self.document = self.directory / "gateway-file-asr-endpoint.json"
        self.document.write_text(json.dumps(DOCUMENT), encoding="utf-8")
        self.values = self.directory / "compute.env"
        self._values(
            ENGINE_ADDRESS="10.43.25.107:18190",
        )

    def _values(self, **overrides: str) -> None:
        lines = [
            "# rendered values",
            "PYTHON_IMAGE=speechnexus-python:test",
            "ENGINE_ADDRESS=10.43.25.107:18190",
        ]
        lines += [f"{key}={value}" for key, value in overrides.items()]
        self.values.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_shim_mode_writes_the_rendered_loopback_pair(self) -> None:
        result = self._run(
            "--mode", "shim", "--file", str(self.document), "--values", str(self.values)
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        written = json.loads(self.document.read_text(encoding="utf-8"))
        self.assertEqual((written["address"], written["port"]), ("127.0.0.1", 18190))
        self.assertEqual(written["target"], DOCUMENT["target"])
        self.assertEqual(written["bearer_token"], DOCUMENT["bearer_token"])
        self.assertEqual(self.document.stat().st_mode & 0o777, 0o600)

    def test_shim_mode_follows_the_rendered_listen_port(self) -> None:
        self._values(SPEECHNEXUS_ENGINE_SHIM_LISTEN_PORT="28190")

        self._run("--mode", "shim", "--file", str(self.document), "--values", str(self.values))

        written = json.loads(self.document.read_text(encoding="utf-8"))
        self.assertEqual(written["port"], 28190)

    def test_direct_mode_names_the_service_address(self) -> None:
        result = self._run(
            "--mode", "direct", "--file", str(self.document), "--values", str(self.values)
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        written = json.loads(self.document.read_text(encoding="utf-8"))
        self.assertEqual((written["address"], written["port"]), ("10.43.25.107", 18190))

    def test_direct_mode_without_the_rendered_value_refuses(self) -> None:
        self.values.write_text("PYTHON_IMAGE=speechnexus-python:test\n", encoding="utf-8")

        result = self._run(
            "--mode", "direct", "--file", str(self.document), "--values", str(self.values)
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("ENGINE_ADDRESS", result.stderr)

    def test_check_reports_drift_and_never_writes(self) -> None:
        for address, port in (("10.42.7.9", 18190), ("127.0.0.1", 18191), ("engine-asr-1", 18190)):
            with self.subTest(address=address, port=port):
                self.document.write_text(
                    json.dumps({**DOCUMENT, "address": address, "port": port}), encoding="utf-8"
                )
                before = self.document.read_text(encoding="utf-8")

                result = self._run(
                    "--mode",
                    "shim",
                    "--check",
                    "--file",
                    str(self.document),
                    "--values",
                    str(self.values),
                )

                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.document.read_text(encoding="utf-8"), before)
                self.assertIn("declared", result.stderr)

    def test_check_agrees_after_rendering(self) -> None:
        self._run("--mode", "shim", "--file", str(self.document), "--values", str(self.values))

        result = self._run(
            "--mode", "shim", "--check", "--file", str(self.document), "--values", str(self.values)
        )

        self.assertEqual(result.returncode, 0)
        self.assertIn("matches", result.stdout)


class ShimTargetTests(unittest.TestCase):
    def test_the_rendered_target_is_forwarded_as_is(self) -> None:
        module = _shim_module()

        self.assertEqual(
            module.parse_target("10.43.25.107:18190", listen=("127.0.0.1", 18190)),
            ("10.43.25.107", 18190),
        )

    def test_an_unusable_target_refuses_startup(self) -> None:
        module = _shim_module()
        for value in ("engine-asr-1", "10.43.25.107:0", "10.43.25.107:70000", ":18190"):
            with self.subTest(value=value), self.assertRaises(SystemExit):
                module.parse_target(value, listen=("127.0.0.1", 18190))

    def test_a_self_forward_refuses_startup(self) -> None:
        module = _shim_module()

        with self.assertRaises(SystemExit) as caught:
            module.parse_target("127.0.0.1:18190", listen=("127.0.0.1", 18190))

        self.assertIn("itself", str(caught.exception))

    def test_the_shim_speaks_no_protocol(self) -> None:
        """A pure forward: no HTTP client, no URL parsing, no second transport.

        The word "retry" appears only in the startup line that tells an operator what
        the shim does *not* do, so the check looks for the libraries and URL prefixes a
        hidden hop would need instead of the word itself.
        """

        source = SHIM.read_text(encoding="utf-8")

        for forbidden in (
            "http://",
            "https://",
            "import requests",
            "import urllib",
            "ProxyHandler",
        ):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
