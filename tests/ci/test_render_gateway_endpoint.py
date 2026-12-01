"""The gateway endpoint's address pair is derived from the rendered value.

``gateway-file-asr-endpoint.json`` carries two kinds of fact: the target identity comes
from the ledger (``render-endpoint.py``), and the address pair is a *deployment* fact.
Before this check the pair was whatever the last operator typed, so a re-rendered
deployment could leave the gateway dialling a stale hop while every other file agreed.

This file proves the derivation, and that the removed shim mode fails loudly. It imports
nothing from the project (the guard job runs it without installed dependencies) and only
calls the scripts as programs; the gateway-side allowlist lives in
``tests/unit/gateway/test_engine_allowed_addresses.py`` where project imports exist.

Mutations that must turn it red:

- dropping the ``--check`` comparison: the drift case then exits 0 and fails;
- rendering anything but ``ENGINE_ADDRESS``: the direct case writes the Service name or
  the loopback pair and fails;
- silently ignoring ``--mode shim`` instead of refusing it: the removal case exits 0 and
  the operator ships a file nothing listens on.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy/cluster/render-gateway-endpoint.py"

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

    def test_shim_mode_is_refused_and_names_the_replacement(self) -> None:
        """The shim is deleted, so asking for its mode must fail loudly.

        Silently ignoring the flag would write nothing while the operator believes the
        loopback pair was rendered - the endpoint file would then point at a port no
        process listens on, and the first sign of that is a failed job.
        """
        before = self.document.read_text(encoding="utf-8")

        result = self._run(
            "--mode", "shim", "--file", str(self.document), "--values", str(self.values)
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("removed", result.stderr)
        self.assertIn("--mode direct", result.stderr)
        self.assertEqual(self.document.read_text(encoding="utf-8"), before)

    def test_shim_mode_writes_nothing_even_when_the_file_is_absent(self) -> None:
        self.document.unlink()

        result = self._run(
            "--mode", "shim", "--file", str(self.document), "--values", str(self.values)
        )

        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.document.exists())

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
                    "direct",
                    "--check",
                    "--file",
                    str(self.document),
                    "--values",
                    str(self.values),
                )

                self.assertEqual(result.returncode, 1)
                self.assertEqual(self.document.read_text(encoding="utf-8"), before)
                self.assertIn("declared", result.stderr)

    def test_a_stale_cluster_ip_is_red_after_the_service_is_rebuilt(self) -> None:
        """The Service rebuild path: one byte of the rendered address moves.

        `svc/engine-asr-*` recreation changes the ClusterIP, so the endpoint file can be
        one byte away from the deployment's fact while everything else looks normal.
        `--check` must exit 1 and name both values -- that is the only mechanism that
        keeps an operator from shipping the old address (D1 定案 (c)).
        """
        rendered = json.loads(json.dumps(DOCUMENT))
        rendered["address"] = "10.43.25.107"
        self.document.write_text(json.dumps(rendered), encoding="utf-8")
        self._run("--mode", "direct", "--file", str(self.document), "--values", str(self.values))
        # A rebuilt Service hands out 10.43.25.108: the file is now one byte stale.
        stale = json.loads(self.document.read_text(encoding="utf-8"))
        stale["address"] = "10.43.25.108"
        self.document.write_text(json.dumps(stale), encoding="utf-8")
        before = self.document.read_text(encoding="utf-8")

        result = self._run(
            "--mode",
            "direct",
            "--check",
            "--file",
            str(self.document),
            "--values",
            str(self.values),
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("10.43.25.108", result.stderr)
        self.assertIn("10.43.25.107", result.stderr)
        self.assertEqual(self.document.read_text(encoding="utf-8"), before)

    def test_check_agrees_after_rendering(self) -> None:
        self._run("--file", str(self.document), "--values", str(self.values))

        result = self._run("--check", "--file", str(self.document), "--values", str(self.values))

        self.assertEqual(result.returncode, 0)
        self.assertIn("matches", result.stdout)


class NoHandWrittenEngineAddressTests(unittest.TestCase):
    """The engine hop address has one source: the rendered values.

    A ClusterIP typed into a manifest or script survives a Service rebuild and re-creates
    exactly the drift `--check` exists to catch, so the declaration forms are checked
    directly: an ``address`` field in a shipendpoint document and an ``ENGINE_ADDRESS``
    assignment may name the loopback hop (a deployment that dials the Service directly
    declares it at run time, from the rendered values), never a literal ClusterIP.
    Documents may quote an observed address as evidence, and `.example.json` files hold
    placeholders that the assembly checker requires an operator to replace.
    """

    ROOTS: tuple[str, ...] = ("deploy", "scripts/dev-env")
    SUFFIXES: frozenset[str] = frozenset({".json", ".yaml", ".yml", ".py", ".sh", ".env"})
    ADDRESS_FIELD = re.compile(r'"address"\s*:\s*"([0-9.]+)"')
    ENGINE_ADDRESS = re.compile(r"ENGINE_ADDRESS=([0-9.]+)")
    LOOPBACK: frozenset[str] = frozenset({"127.0.0.1"})

    def _documents(self) -> Iterator[Path]:
        for root in self.ROOTS:
            for path in sorted((ROOT / root).rglob("*")):
                if path.suffix not in self.SUFFIXES or "example" in path.name:
                    continue
                if "runtime" in path.parts:
                    continue
                if not path.is_file():
                    continue
                yield path

    def test_no_shipendpoint_document_carries_a_cluster_ip(self) -> None:
        offenders: list[str] = []
        for path in self._documents():
            text = path.read_text(encoding="utf-8", errors="replace")
            patterns = [self.ADDRESS_FIELD]
            # `versions.env` *is* the single declaration point (gitignored, one line per
            # install fact), so the address is expected there and nowhere else.
            if path.name != "versions.env":
                patterns.append(self.ENGINE_ADDRESS)
            for pattern in patterns:
                for match in pattern.finditer(text):
                    if match.group(1) not in self.LOOPBACK:
                        offenders.append(f"{path.relative_to(ROOT)}: {match.group(0)}")
        self.assertEqual(offenders, [], "\n".join(offenders))

    def test_the_renderer_is_the_only_writer_of_the_address_pair(self) -> None:
        """Only the renderer may write the endpoint file's address pair.

        Any other writer would bypass the single declaration point, so the check looks
        for the field names in the code that touches endpoint documents.
        """

        writers = [
            path.relative_to(ROOT).as_posix()
            for path in self._documents()
            if path.name != "render-gateway-endpoint.py"
            and "render-gateway-endpoint" in path.read_text(encoding="utf-8", errors="replace")
            and '["address"] =' in path.read_text(encoding="utf-8", errors="replace")
        ]
        self.assertEqual(writers, [], "\n".join(writers))


if __name__ == "__main__":
    unittest.main()
