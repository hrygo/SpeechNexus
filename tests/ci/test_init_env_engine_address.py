"""The engine address is an install fact, not whatever the last render left behind.

#1253: the engine is a Pod behind a stable Service, so the address the host-side shim
dials is that Service's ClusterIP. It must come from the single definition point
(``versions.env``, next to ``COORDINATION_DB_ADDRESS``) rather than from the value the
previous ``compute.env`` happened to hold -- that carry-over is how a stale docker-era
container address (``172.17.0.6:18190``) got rendered into the live file on 2026-11-29
and left the shim with "No route to host".

This test imports ``init-env.py`` and calls the pure renderer. It points the module's
``COMPUTE`` at a temp path, so it never reads or writes the real
``.runtime/cluster/compute.env``, generates no secrets and touches no cluster.

Mutations that must turn it red:

- dropping the ``versions.env`` preference (falling back to the carried-over value
  first): the first case then renders the stale address and fails;
- rendering a default when neither source has one: the third case then renders a
  guess instead of the empty value Compose refuses to start on.
"""

from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
INIT_ENV = ROOT / "deploy/cluster/init-env.py"

VALUES = {
    "SPEECHNEXUS_SILERO_VAD_PATH": "/models/silero-vad/silero_vad.onnx",
    # render_compute reads these through; only their presence matters here.
    "SPEECHNEXUS_GATEWAY_CONTROL_DATABASE_URL": "postgresql://sn:pw@10.43.106.203:5432/x",
    "SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL": "postgresql://sn:pw@10.43.106.203:5432/x",
    "SPEECHNEXUS_JOB_DISPATCH_DATABASE_URL": "postgresql://sn:pw@10.43.106.203:5432/x",
    "SPEECHNEXUS_DISABLE_DATABASE_URL": "postgresql://sn:pw@10.43.106.203:5432/x",
    "SPEECHNEXUS_DISABLE_SETTLEMENT_DATABASE_URL": "postgresql://sn:pw@10.43.106.203:5432/x",
    "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL": "component-token",
    "MINIO_ROOT_USER": "speechnexus",
    "MINIO_ROOT_PASSWORD": "pw",
    "POSTGRES_USER": "speechnexus",
    "POSTGRES_PASSWORD": "pw",
}
VERSIONS = {
    "ASR_MODEL_DIR": "/models/Qwen3-ASR-1.7B",
    "REPO_SHA": "abc12345",
    "PYTHON_IMAGE": "speechnexus-python:abc12345-r1",
    "ENGINE_ADDRESS": "10.43.25.107:18190",
}


def _module(compute: Path) -> Any:
    """A fresh module instance whose ``COMPUTE`` points at ``compute``."""
    spec = importlib.util.spec_from_file_location("sn_init_env", INIT_ENV)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.COMPUTE = compute
    return module


def _engine_address(rendered: str) -> str:
    for line in rendered.splitlines():
        if line.startswith("ENGINE_ADDRESS="):
            return line.partition("=")[2]
    raise AssertionError("render_compute dropped ENGINE_ADDRESS")


class EngineAddressTests(unittest.TestCase):
    def test_versions_fact_wins_over_the_carried_over_value(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stale = Path(tmp) / "compute.env"
            # What a previous docker-era render left in compute.env; the trap this fixes.
            stale.write_text("ENGINE_ADDRESS=172.17.0.6:18190\n")
            module = _module(stale)
            self.assertEqual(
                _engine_address(module.render_compute(dict(VALUES), VERSIONS)),
                "10.43.25.107:18190",
            )

    def test_installation_without_the_key_keeps_what_it_already_has(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            existing = Path(tmp) / "compute.env"
            existing.write_text("ENGINE_ADDRESS=10.43.25.107:18190\n")
            module = _module(existing)
            versions = {k: v for k, v in VERSIONS.items() if k != "ENGINE_ADDRESS"}
            self.assertEqual(
                _engine_address(module.render_compute(dict(VALUES), versions)),
                "10.43.25.107:18190",
            )

    def test_neither_source_renders_empty_so_compose_refuses_to_start(self) -> None:
        module = _module(Path("/nonexistent/compute.env"))
        versions = {k: v for k, v in VERSIONS.items() if k != "ENGINE_ADDRESS"}
        self.assertEqual(_engine_address(module.render_compute(dict(VALUES), versions)), "")


class EngineAllowedAddressesTests(unittest.TestCase):
    """The gateway's allowlist is rendered from the same single address value.

    A declaration kept in `versions.env`/compose by hand would be a second definition
    point: re-render the ClusterIP and the allowlist would still name the old host, so
    the gateway would refuse its own endpoint. This proves the derivation and, in the
    same case, that the shim form stays usable during the transition.
    """

    def test_the_allowlist_holds_the_loopback_and_the_engine_host(self) -> None:
        module = _module(Path(tempfile.mkdtemp()) / "compute.env")

        self.assertEqual(
            module.engine_allowed_addresses("10.43.25.107:18190"), "127.0.0.1,10.43.25.107"
        )

    def test_an_empty_address_renders_an_empty_allowlist(self) -> None:
        module = _module(Path(tempfile.mkdtemp()) / "compute.env")

        self.assertEqual(module.engine_allowed_addresses(""), "")

    def test_ipv6_hosts_are_unbracketed(self) -> None:
        module = _module(Path(tempfile.mkdtemp()) / "compute.env")

        self.assertEqual(module.engine_allowed_addresses("[fd00::1]:18190"), "127.0.0.1,fd00::1")


if __name__ == "__main__":
    unittest.main()
