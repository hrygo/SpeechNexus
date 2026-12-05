"""Execute the rendered compute config-init with synthetic, local mounts."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy/cluster/compute/compose.yaml"
PRIVATE_EXAMPLES = ROOT / "deploy/private"
TTS_CONFIG = "gateway-file-tts.json"
TTS_ENDPOINT = "gateway-file-tts-endpoint.json"
TTS_CA = "gateway-file-tts-ca.pem"
CONFIG_KEY = "SPEECHNEXUS_GATEWAY_FILE_TTS_CONFIG_FILE"
ACCESS_KEY = "SPEECHNEXUS_GATEWAY_FILE_TTS_OBJECT_ACCESS_KEY"
SECRET_KEY = "SPEECHNEXUS_GATEWAY_FILE_TTS_OBJECT_SECRET_KEY"
ALLOWLIST = "ENGINE_ALLOWED_ADDRESSES"


def assert_existing_host_path(
    test: unittest.TestCase,
    mount: dict[str, Any],
    render: Callable[[Path], dict[str, Any]],
) -> None:
    """Compare both bind options as projected by the same Compose release."""
    volumes = [
        {
            "type": "bind",
            "source": mount["source"],
            "target": target,
            "bind": {"create_host_path": create},
        }
        for target, create in (("/create", True), ("/require", False))
    ]
    with tempfile.TemporaryDirectory() as directory:
        probe = Path(directory) / "bind-probe.json"
        service = {"image": "example.invalid/speechnexus:test", "volumes": volumes}
        probe.write_text(json.dumps({"services": {"probe": service}}))
        rendered = render(probe)["probe"]["volumes"]
    choices = {entry["target"]: entry.get("bind", {}).get("create_host_path") for entry in rendered}
    test.assertIsNot(choices["/create"], choices["/require"])
    test.assertIs(
        mount.get("bind", {}).get("create_host_path"),
        choices["/require"],
        f"{mount['target']} must refuse a missing host path",
    )


@unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI is required to render the unit")
class ComputeFileTtsAssemblyTests(unittest.TestCase):
    def setUp(self) -> None:
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.private = self.work / "private"
        self.private.mkdir()
        self.staged = self.work / "out"
        self.staged.mkdir()
        self.asr_endpoint = self.work / "asr-endpoint.json"
        self.asr_endpoint.write_text(json.dumps({"address": "10.6.0.2", "port": 18000}))
        self.vad = self.work / "vad.onnx"
        self.vad.write_bytes(b"synthetic-vad")
        self.path = os.defpath + os.pathsep + str(Path(shutil.which("docker") or "").parent)
        version = subprocess.run(
            ["docker", "compose", "version"],
            env={"PATH": self.path},
            capture_output=True,
            check=False,
            timeout=10,
        )
        if version.returncode:
            self.skipTest("Docker Compose CLI is unavailable")
        self.base = {
            "PYTHON_IMAGE": "example.invalid/speechnexus:test",
            "CONTROLLER_IMAGE": "example.invalid/controller:test",
            "COMPUTE_NODE_ID": "node-fixture",
            "COMPUTE_GATEWAY_ID": "gateway-fixture",
            "SILERO_VAD_PATH": str(self.vad),
            ALLOWLIST: "127.0.0.1,10.6.0.2",
            "MINIO_ROOT_USER": "asr-identity",
            "MINIO_ROOT_PASSWORD": "asr-test-secret",
        }
        self.enabled = {
            "FILE_TTS_ENABLED": "true",
            "FILE_TTS_PRIVATE_DIR": str(self.private),
            "FILE_TTS_ENGINE_ADDRESS": "10.6.0.3:18101",
            "FILE_TTS_RESULT_BUCKET": "test-speechnexus-results",
            CONFIG_KEY: f"/etc/speechnexus/{TTS_CONFIG}",
            ACCESS_KEY: "tts-identity",
            SECRET_KEY: "tts-test-secret",
            ALLOWLIST: self.base[ALLOWLIST] + ",10.6.0.3",
        }
        self.owner_changes = self.work / "owner-changes.jsonl"
        self.bin = self.work / "bin"
        self.bin.mkdir()

    def render(self, overrides: dict[str, str], *, compose: Path = COMPOSE) -> dict[str, Any]:
        env_file = self.work / "compute.env"
        env_file.write_text(
            "".join(f"{key}='{value}'\n" for key, value in {**self.base, **overrides}.items())
        )
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                str(env_file),
                "-f",
                str(compose),
                "config",
                "--format",
                "json",
            ],
            env={"PATH": self.path},
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return cast(dict[str, Any], json.loads(result.stdout)["services"])

    def run_initializer(self, service: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        """Recreate the declared mount targets and use the real install with a host UID shim."""
        # The test runs without a daemon or root. Only ownership is recorded and
        # mapped to the current UID. File writes/modes and the command stay real.
        install = self.bin / "install"
        install.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "ownership = []\n"
            "for flag in ('-o', '-g'):\n"
            "    index = args.index(flag)\n"
            "    ownership.append(int(args[index + 1]))\n"
            "    del args[index:index + 2]\n"
            "with open(os.environ['TEST_OWNER_LOG'], 'a') as log:\n"
            "    log.write(json.dumps([args[-1], *ownership]) + '\\n')\n"
            "os.execv('/usr/bin/install', ['install', *args])\n"
        )
        install.chmod(0o700)
        (self.bin / "python").unlink(missing_ok=True)
        (self.bin / "python").symlink_to(sys.executable)

        for mount in service["volumes"]:
            if mount["type"] == "bind":
                target = self.work / mount["target"].lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                source = Path(mount["source"])
                # The ASR descriptor is a deployment file and is absent in git.
                if mount["target"] == "/src/gateway-file-asr-endpoint.json":
                    source = self.asr_endpoint
                target.unlink(missing_ok=True)
                target.symlink_to(source)

        command = [
            re.sub(r"/(src|out|spool|ingress|controller|scripts)\b", rf"{self.work}/\1", arg)
            for arg in service["command"]
        ]
        return subprocess.run(
            [*service["entrypoint"], *command],
            env={
                **service.get("environment", {}),
                "PATH": f"{self.bin}{os.pathsep}{self.path}",
                "PYTHONPATH": str(ROOT / "execution-gateway/src"),
                "TEST_OWNER_LOG": str(self.owner_changes),
            },
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

    def write_private(self, *, ca: str | None = None) -> None:
        config = json.loads((PRIVATE_EXAMPLES / "gateway-file-tts.example.json").read_text())
        config["controlled_endpoint_file"] = f"/etc/speechnexus/{TTS_ENDPOINT}"
        config["objects"].update(
            result_bucket=self.enabled["FILE_TTS_RESULT_BUCKET"], tls_ca_file=ca
        )
        (self.private / TTS_CONFIG).write_text(json.dumps(config))
        endpoint = json.loads(
            (PRIVATE_EXAMPLES / "gateway-file-tts-endpoint.example.json").read_text()
        )
        endpoint.update(address="10.6.0.3", port=18101)
        (self.private / TTS_ENDPOINT).write_text(json.dumps(endpoint))

    def test_enabled_lane_stages_only_fixed_private_files_and_wires_gateway(self) -> None:
        self.write_private(ca=f"/etc/speechnexus/{TTS_CA}")
        (self.private / TTS_CA).write_bytes(b"synthetic ca bytes")
        (self.private / "unrelated.json").write_bytes(b"unrelated")
        services = self.render(self.enabled)
        gateway = services["gateway"]
        self.assertEqual(
            gateway["depends_on"]["config-init"]["condition"], "service_completed_successfully"
        )
        for key in (CONFIG_KEY, ACCESS_KEY, SECRET_KEY):
            self.assertEqual(gateway["environment"].get(key), self.enabled[key])
        bind = next(
            volume
            for volume in services["config-init"]["volumes"]
            if volume["target"] == "/src/tts"
        )
        self.assertEqual(Path(bind["source"]), self.private)
        self.assertTrue(bind["read_only"])
        assert_existing_host_path(self, bind, lambda probe: self.render({}, compose=probe))
        result = self.run_initializer(services["config-init"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            {p.name for p in self.staged.iterdir()},
            {
                "gateway-file-asr.json",
                "gateway-file-asr-endpoint.json",
                "silero_vad.onnx",
                TTS_CONFIG,
                TTS_ENDPOINT,
                TTS_CA,
            },
        )
        ownership = {
            Path(name).name: (uid, gid)
            for name, uid, gid in (
                json.loads(line) for line in self.owner_changes.read_text().splitlines()
            )
        }
        for name in (TTS_CONFIG, TTS_ENDPOINT, TTS_CA):
            with self.subTest(name=name):
                path = self.staged / name
                self.assertEqual(path.read_bytes(), (self.private / name).read_bytes())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(ownership[name], (10001, 10001))

    def test_default_does_not_stage_tts_or_activate_old_volume_files(self) -> None:
        self.write_private()
        (self.staged / TTS_CONFIG).write_bytes(b"old tts config")
        services = self.render({})
        for key in (CONFIG_KEY, ACCESS_KEY, SECRET_KEY):
            self.assertFalse(services["gateway"]["environment"].get(key))
        init = services["config-init"]
        self.assertNotIn(str(self.private), [volume["source"] for volume in init["volumes"]])
        result = self.run_initializer(init)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.staged / TTS_CONFIG).read_bytes(), b"old tts config")
        self.assertFalse((self.staged / TTS_ENDPOINT).exists())

    def test_partial_or_inconsistent_inputs_refuse_before_gateway(self) -> None:
        self.write_private()
        for changes, label in (
            ({"FILE_TTS_ENABLED": "yes"}, "FILE_TTS_ENABLED"),
            ({"FILE_TTS_ENABLED": "false"}, "FILE_TTS_ENABLED"),
            ({"FILE_TTS_PRIVATE_DIR": "./relative"}, "FILE_TTS_PRIVATE_DIR"),
            ({"FILE_TTS_PRIVATE_DIR": "/"}, "FILE_TTS_PRIVATE_DIR"),
            ({CONFIG_KEY: ""}, CONFIG_KEY),
            ({CONFIG_KEY: "/etc/speechnexus/unrelated.json"}, CONFIG_KEY),
            ({ACCESS_KEY: "   "}, ACCESS_KEY),
            ({SECRET_KEY: ""}, SECRET_KEY),
            ({ACCESS_KEY: self.base["MINIO_ROOT_USER"]}, ACCESS_KEY),
            ({SECRET_KEY: self.base["MINIO_ROOT_PASSWORD"]}, SECRET_KEY),
            ({"FILE_TTS_ENGINE_ADDRESS": "10.6.0.2:18000"}, "FILE_TTS_ENGINE_ADDRESS"),
            ({ALLOWLIST: "10.6.0.2"}, ALLOWLIST),
            ({"FILE_TTS_RESULT_BUCKET": "wrong-results"}, "FILE_TTS_RESULT_BUCKET"),
        ):
            with self.subTest(label=label, changes=changes):
                services = self.render({**self.enabled, **changes})
                result = self.run_initializer(services["config-init"])
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(label, result.stderr)
                self.assertFalse((self.staged / TTS_CONFIG).exists())

    def test_missing_ca_and_endpoint_cannot_use_stale_files(self) -> None:
        self.write_private(ca=f"/etc/speechnexus/{TTS_CA}")
        (self.staged / TTS_CA).write_bytes(b"stale ca")
        init = self.render(self.enabled)["config-init"]
        result = self.run_initializer(init)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(TTS_CA, result.stderr)

        (self.private / TTS_ENDPOINT).unlink()
        (self.staged / TTS_ENDPOINT).write_bytes(b"stale endpoint")
        result = self.run_initializer(init)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(TTS_ENDPOINT, result.stderr)
        self.assertFalse((self.staged / TTS_CONFIG).exists())

    def test_unreferenced_ca_is_not_staged(self) -> None:
        self.write_private()
        (self.private / TTS_CA).write_bytes(b"unreferenced ca")
        result = self.run_initializer(self.render(self.enabled)["config-init"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.staged / TTS_CONFIG).exists())
        self.assertFalse((self.staged / TTS_CA).exists())

    def test_fixed_tts_inputs_cannot_be_retargeted_or_incomplete(self) -> None:
        init = self.render(self.enabled)["config-init"]
        for name, key, value, error in (
            (TTS_CONFIG, "controlled_endpoint_file", "/etc/speechnexus/other.json", TTS_ENDPOINT),
            (TTS_ENDPOINT, "target", {}, TTS_ENDPOINT),
            (TTS_ENDPOINT, "bearer_token", "sample-not-a-native-key", TTS_ENDPOINT),
            (
                TTS_CONFIG,
                "objects",
                {
                    "result_bucket": self.enabled["FILE_TTS_RESULT_BUCKET"],
                    "tls_ca_file": "/etc/speechnexus/asr-ca.pem",
                },
                TTS_CA,
            ),
        ):
            with self.subTest(name=name, key=key):
                self.write_private()
                path = self.private / name
                payload = json.loads(path.read_bytes())
                payload[key] = value
                path.write_text(json.dumps(payload))
                result = self.run_initializer(init)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(error, result.stderr)
                self.assertNotIn("sample-not-a-native-key", result.stderr)
                self.assertFalse((self.staged / TTS_CONFIG).exists())

        self.write_private()
        descriptor = self.private / TTS_ENDPOINT
        redirected = self.private / "redirected.json"
        descriptor.rename(redirected)
        descriptor.symlink_to(redirected)
        result = self.run_initializer(init)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(TTS_ENDPOINT, result.stderr)
        self.assertFalse((self.staged / TTS_CONFIG).exists())

    def test_tts_cannot_share_the_address_of_the_actual_asr_hop(self) -> None:
        self.write_private()
        asr_host = json.loads(self.asr_endpoint.read_text())["address"]
        descriptor = self.private / TTS_ENDPOINT
        endpoint = json.loads(descriptor.read_text())
        endpoint["address"] = asr_host
        descriptor.write_text(json.dumps(endpoint))
        expected = f"{asr_host}:{endpoint['port']}"
        init = self.render({**self.enabled, "FILE_TTS_ENGINE_ADDRESS": expected})["config-init"]
        result = self.run_initializer(init)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("separate private TTS endpoint", result.stderr)
        self.assertFalse((self.staged / TTS_CONFIG).exists())


if __name__ == "__main__":
    unittest.main()
