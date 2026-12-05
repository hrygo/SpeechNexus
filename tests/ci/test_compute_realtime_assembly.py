"""Compute realtime configuration uses explicit, per-lane deployment inputs."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from tests.ci.test_compute_file_tts_assembly import assert_existing_host_path
from tests.ci.test_init_env_engine_address import ROOT, VALUES, VERSIONS, _module

ASR_CONFIG_KEY = "SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE"
ASR_PREVIEW_CONFIG_KEY = "SPEECHNEXUS_GATEWAY_REALTIME_ASR_PREVIEW_ENDPOINT_FILE"
ASR_PREVIEW_ADDRESS_KEY = "REALTIME_ASR_PREVIEW_ENGINE_ADDRESS"
ASR_PREVIEW_ENDPOINT = "gateway-realtime-asr-preview-endpoint.json"
ASR_PREVIEW_ADDRESS = "10.43.1.12"
ASR_PREVIEW_PORT = 18192
TTS_CONFIG_KEY = "SPEECHNEXUS_GATEWAY_REALTIME_TTS_CONFIG_FILE"
PRIVATE_DIRECTORY = "/srv/speechnexus/realtime-private"
COMPOSE = ROOT / "deploy/cluster/compute/compose.yaml"


class ComputeRealtimeRenderTests(unittest.TestCase):
    def render(
        self, *, identities: dict[str, str] | None = None, **overrides: str
    ) -> dict[str, str]:
        with TemporaryDirectory() as work:
            module = _module(Path(work) / "compute.env")
            return dict(
                line.split("=", 1)
                for line in module.render_compute(
                    {**VALUES, **(identities or {})}, {**VERSIONS, **overrides}
                ).splitlines()
                if not line.startswith("#")
            )

    def test_default_does_not_render_realtime_paths_or_expand_the_allowlist(self) -> None:
        env = self.render()
        self.assertEqual(env["COMPUTE_NODE_ID"], "node-megacube-1")
        self.assertEqual(env["COMPUTE_GATEWAY_ID"], "gateway-megacube-1")
        self.assertNotIn(ASR_CONFIG_KEY, env)
        self.assertNotIn(ASR_PREVIEW_CONFIG_KEY, env)
        self.assertNotIn(ASR_PREVIEW_ADDRESS_KEY, env)
        self.assertNotIn(TTS_CONFIG_KEY, env)
        self.assertEqual(env["ENGINE_ALLOWED_ADDRESSES"], "127.0.0.1,10.43.25.107")

    def test_compute_refuses_an_incomplete_identity_pair(self) -> None:
        with self.assertRaisesRegex(ValueError, "Set COMPUTE_NODE_ID and COMPUTE_GATEWAY_ID"):
            self.render(identities={"COMPUTE_NODE_ID": "node-fixture-b"})

    def test_both_enabled_lanes_render_fixed_paths_and_declared_engine_hosts(self) -> None:
        env = self.render(
            REALTIME_PRIVATE_DIR=PRIVATE_DIRECTORY,
            REALTIME_ASR_ENABLED="true",
            REALTIME_ASR_ENGINE_ADDRESS="10.43.1.10:18190",
            REALTIME_TTS_ENABLED="true",
            REALTIME_TTS_ENGINE_ADDRESS="10.43.1.11:18191",
        )
        self.assertEqual(env["REALTIME_PRIVATE_DIR"], PRIVATE_DIRECTORY)
        self.assertEqual(env[ASR_CONFIG_KEY], "/etc/speechnexus/gateway-realtime-asr-endpoint.json")
        self.assertEqual(env[TTS_CONFIG_KEY], "/etc/speechnexus/gateway-realtime-tts.json")
        self.assertEqual(
            env["ENGINE_ALLOWED_ADDRESSES"], "127.0.0.1,10.43.25.107,10.43.1.10,10.43.1.11"
        )

    def test_refuses_partial_or_off_lane_configuration(self) -> None:
        with self.assertRaisesRegex(ValueError, "REALTIME_PRIVATE_DIR"):
            self.render(REALTIME_TTS_ENABLED="true", REALTIME_TTS_ENGINE_ADDRESS="10.43.1.11:18191")
        with self.assertRaisesRegex(ValueError, "REALTIME_ASR_ENGINE_ADDRESS"):
            self.render(REALTIME_ASR_ENABLED="true", REALTIME_PRIVATE_DIR=PRIVATE_DIRECTORY)
        with self.assertRaisesRegex(ValueError, "REALTIME_TTS_ENGINE_ADDRESS"):
            self.render(REALTIME_TTS_ENGINE_ADDRESS="10.43.1.11:18191")
        with self.assertRaisesRegex(ValueError, f"{ASR_PREVIEW_ADDRESS_KEY}.*REALTIME_ASR_ENABLED"):
            self.render(REALTIME_ASR_PREVIEW_ENGINE_ADDRESS="10.43.1.12:18192")

    def test_single_lane_does_not_configure_the_other_processor(self) -> None:
        env = self.render(
            REALTIME_PRIVATE_DIR=PRIVATE_DIRECTORY,
            REALTIME_ASR_ENABLED="true",
            REALTIME_ASR_ENGINE_ADDRESS="10.43.1.10:18190",
            REALTIME_ASR_PREVIEW_ENGINE_ADDRESS="",
        )
        self.assertIn(ASR_CONFIG_KEY, env)
        self.assertNotIn(ASR_PREVIEW_CONFIG_KEY, env)
        self.assertNotIn(ASR_PREVIEW_ADDRESS_KEY, env)
        self.assertNotIn(TTS_CONFIG_KEY, env)

    def test_preview_address_renders_a_separate_asr_endpoint_and_allowlist_entry(self) -> None:
        address = f"{ASR_PREVIEW_ADDRESS}:{ASR_PREVIEW_PORT}"
        env = self.render(
            REALTIME_PRIVATE_DIR=PRIVATE_DIRECTORY,
            REALTIME_ASR_ENABLED="true",
            REALTIME_ASR_ENGINE_ADDRESS="10.43.1.10:18190",
            REALTIME_ASR_PREVIEW_ENGINE_ADDRESS=address,
        )
        self.assertEqual(env[ASR_PREVIEW_ADDRESS_KEY], address)
        self.assertEqual(env[ASR_PREVIEW_CONFIG_KEY], f"/etc/speechnexus/{ASR_PREVIEW_ENDPOINT}")
        self.assertEqual(env[ASR_CONFIG_KEY], "/etc/speechnexus/gateway-realtime-asr-endpoint.json")
        self.assertEqual(
            env["ENGINE_ALLOWED_ADDRESSES"],
            f"127.0.0.1,10.43.25.107,10.43.1.10,{ASR_PREVIEW_ADDRESS}",
        )

    @unittest.skipUnless(shutil.which("docker"), "Docker Compose CLI required")
    def test_compose_connects_rendered_settings_to_initializer_and_gateway(self) -> None:
        identities = {
            "COMPUTE_NODE_ID": "node-fixture-b",
            "COMPUTE_GATEWAY_ID": "gateway-fixture-b",
        }
        enabled = self.render(
            identities=identities,
            REALTIME_PRIVATE_DIR=PRIVATE_DIRECTORY,
            REALTIME_ASR_ENABLED="true",
            REALTIME_ASR_ENGINE_ADDRESS="10.43.1.10:18190",
            REALTIME_ASR_PREVIEW_ENGINE_ADDRESS=f"{ASR_PREVIEW_ADDRESS}:{ASR_PREVIEW_PORT}",
            REALTIME_TTS_ENABLED="true",
            REALTIME_TTS_ENGINE_ADDRESS="10.43.1.11:18191",
        )
        docker = shutil.which("docker")
        assert docker is not None
        compose_version = subprocess.run(
            [docker, "compose", "version"], capture_output=True, check=False, timeout=10
        )
        if compose_version.returncode:
            self.skipTest("Docker Compose CLI is unavailable")

        def render(compose: Path) -> dict[str, Any]:
            result = subprocess.run(
                [
                    docker,
                    "compose",
                    "--env-file",
                    os.devnull,
                    "-f",
                    compose,
                    "config",
                    "--format",
                    "json",
                ],
                env={"PATH": f"{Path(docker).parent}{os.pathsep}{os.defpath}", **enabled},
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return cast(dict[str, Any], json.loads(result.stdout)["services"])

        services = render(COMPOSE)
        initializer, gateway = services["config-init"], services["gateway"]
        for unit in (initializer, gateway):
            self.assertEqual(
                unit["environment"]["SPEECHNEXUS_GATEWAY_NODE_ID"], identities["COMPUTE_NODE_ID"]
            )
            self.assertEqual(
                unit["environment"]["SPEECHNEXUS_GATEWAY_GATEWAY_ID"],
                identities["COMPUTE_GATEWAY_ID"],
            )
        self.assertEqual(
            services["controller"]["environment"]["SPEECHNEXUS_CONTROLLER_NODE_ID"],
            identities["COMPUTE_NODE_ID"],
        )
        disable = services["binding-disable-worker"]["environment"]
        self.assertEqual(disable["SPEECHNEXUS_DISABLE_NODE_ID"], identities["COMPUTE_NODE_ID"])
        self.assertEqual(
            disable["SPEECHNEXUS_DISABLE_GATEWAY_ID"], identities["COMPUTE_GATEWAY_ID"]
        )
        for key in (ASR_CONFIG_KEY, ASR_PREVIEW_CONFIG_KEY, TTS_CONFIG_KEY):
            self.assertEqual(initializer["environment"].get(key), enabled[key])
            self.assertEqual(gateway["environment"].get(key), enabled[key])
        for key in (
            "REALTIME_ASR_ENGINE_ADDRESS",
            ASR_PREVIEW_ADDRESS_KEY,
            "REALTIME_TTS_ENGINE_ADDRESS",
        ):
            self.assertEqual(initializer["environment"].get(key), enabled[key])
        mounts = {volume["target"]: volume for volume in initializer["volumes"]}
        private_mount = mounts["/src/realtime"]
        self.assertEqual(private_mount["type"], "bind")
        self.assertEqual(private_mount["source"], PRIVATE_DIRECTORY)
        self.assertTrue(private_mount["read_only"])
        assert_existing_host_path(self, private_mount, render)
        self.assertTrue(mounts["/scripts/stage_realtime.py"]["read_only"])
        self.assertIn(
            "python /scripts/stage_realtime.py /src/realtime /out", initializer["command"][0]
        )
        self.assertEqual(
            gateway["depends_on"]["config-init"]["condition"], "service_completed_successfully"
        )


@unittest.skipUnless(
    importlib.util.find_spec("speechnexus_gateway"), "local workspace dependencies required"
)
class ComputeRealtimeStagingTests(unittest.TestCase):
    def setUp(self) -> None:
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.source = Path(work.name) / "source"
        self.output = Path(work.name) / "output"
        self.bin = Path(work.name) / "bin"
        for directory in (self.source, self.output, self.bin):
            directory.mkdir()
        install = self.bin / "install"
        # File installation and modes are real. Only the root-only ownership change is omitted.
        install.write_text(
            "#!/bin/sh\n[ \"$1 $2 $3 $4\" = '-o 10001 -g 10001' ] || exit 3\n"
            'shift 4\nexec /usr/bin/install "$@"\n'
        )
        install.chmod(0o700)
        self.asr = "gateway-realtime-asr-endpoint.json"
        self.tts = "gateway-realtime-tts.json"
        self.tts_endpoint = "gateway-realtime-tts-endpoint.json"
        self.env = {
            "PATH": f"{self.bin}{os.pathsep}{os.defpath}",
            "REALTIME_PRIVATE_DIR": str(self.source),
            "REALTIME_ASR_ENGINE_ADDRESS": "10.43.1.10:18190",
            "REALTIME_TTS_ENGINE_ADDRESS": "10.43.1.11:18191",
            ASR_CONFIG_KEY: f"/etc/speechnexus/{self.asr}",
            TTS_CONFIG_KEY: f"/etc/speechnexus/{self.tts}",
            "SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES": "127.0.0.1,10.43.1.10,10.43.1.11",
            "SPEECHNEXUS_GATEWAY_NODE_ID": "node-megacube-1",
            "SPEECHNEXUS_GATEWAY_GATEWAY_ID": "gateway-megacube-1",
        }
        for lane, name, address, port in (
            ("asr", self.asr, "10.43.1.10", 18190),
            ("tts", self.tts_endpoint, "10.43.1.11", 18191),
        ):
            self.write(
                name,
                {
                    "protocol": "vllm_api_key_v1",
                    "address": address,
                    "port": port,
                    "served_model": f"synthetic-{lane}",
                    "bearer_token": "12" * 32,
                    "target": {
                        "host_node_id": "node-megacube-1",
                        "gateway_id": "gateway-megacube-1",
                        "pool_id": f"{lane}-realtime",
                        "instance_id": f"engine-{lane}",
                        "instance_generation": 1,
                        "binding_revision_id": f"binding-{lane}",
                    },
                },
            )
        self.write(
            self.tts,
            {
                "protocol": "realtime_tts_v1",
                "controlled_endpoint_file": f"/etc/speechnexus/{self.tts_endpoint}",
                "builtin_voice_binding": {
                    "voice_id": "voice-test",
                    "voice_revision": "1",
                    "voice_revision_id": "voice-test-rev-1",
                    "native_speaker_id": "test-speaker",
                },
                "tts_policy": {
                    "config_revision": "test-policy",
                    "voice": "test-speaker",
                    "task": "CustomVoice",
                    "instructions": "",
                    "speed": 1.0,
                    "engine_format": "pcm",
                    "sample_rate_hz": 24000,
                    "language": None,
                    "seed": None,
                    "max_pcm_bytes": 1048576,
                    "max_audio_ms": 5000,
                    "timeout_seconds": 10.0,
                },
            },
        )

    def write(self, name: str, document: dict[str, object]) -> None:
        path = self.source / name
        path.write_text(json.dumps(document), encoding="utf-8")
        path.chmod(0o600)

    def stage(self, **overrides: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                ROOT / "deploy/cluster/compute/stage_realtime.py",
                self.source,
                self.output,
            ],
            env={**self.env, **overrides},
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )

    def test_both_lanes_stage_only_validated_private_files(self) -> None:
        result = self.stage()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            {path.name for path in self.output.iterdir()}, {self.asr, self.tts, self.tts_endpoint}
        )
        for path in self.output.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(path.read_bytes(), (self.source / path.name).read_bytes())

    def configure_preview(self) -> dict[str, str]:
        descriptor = json.loads((self.source / self.asr).read_bytes())
        descriptor.update(
            address=ASR_PREVIEW_ADDRESS,
            port=ASR_PREVIEW_PORT,
            served_model="synthetic-asr-preview",
        )
        descriptor["target"].update(
            instance_id="engine-asr-preview",
            binding_revision_id="binding-asr-preview",
        )
        self.write(ASR_PREVIEW_ENDPOINT, descriptor)
        return {
            ASR_PREVIEW_ADDRESS_KEY: f"{ASR_PREVIEW_ADDRESS}:{ASR_PREVIEW_PORT}",
            ASR_PREVIEW_CONFIG_KEY: f"/etc/speechnexus/{ASR_PREVIEW_ENDPOINT}",
            "SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES": (
                self.env["SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES"] + f",{ASR_PREVIEW_ADDRESS}"
            ),
        }

    def test_preview_stages_only_when_explicitly_configured(self) -> None:
        preview = self.configure_preview()
        destination = self.output / ASR_PREVIEW_ENDPOINT
        off = self.stage()
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertFalse(destination.exists())

        enabled = self.stage(**preview)
        self.assertEqual(enabled.returncode, 0, enabled.stderr)
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        self.assertEqual(
            destination.read_bytes(), (self.source / ASR_PREVIEW_ENDPOINT).read_bytes()
        )

    def test_preview_refuses_mismatch_or_incomplete_configuration_before_installing(self) -> None:
        preview = self.configure_preview()
        for overrides, message in (
            ({ASR_PREVIEW_ADDRESS_KEY: f"{ASR_PREVIEW_ADDRESS}:18193"}, ASR_PREVIEW_ADDRESS_KEY),
            ({ASR_PREVIEW_CONFIG_KEY: ""}, ASR_PREVIEW_CONFIG_KEY),
            ({ASR_PREVIEW_CONFIG_KEY: f"/etc/speechnexus/{self.asr}"}, ASR_PREVIEW_CONFIG_KEY),
            ({ASR_CONFIG_KEY: "", "REALTIME_ASR_ENGINE_ADDRESS": ""}, ASR_PREVIEW_ADDRESS_KEY),
            (
                {
                    "SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES": self.env[
                        "SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES"
                    ]
                },
                ASR_PREVIEW_CONFIG_KEY,
            ),
        ):
            with self.subTest(overrides=overrides):
                result = self.stage(**(preview | overrides))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn("12" * 32, result.stderr)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_rejects_mismatched_lane_address_or_gateway_without_installing_any_files(self) -> None:
        for overrides, message in (
            ({"REALTIME_TTS_ENGINE_ADDRESS": "10.43.1.11:18192"}, "REALTIME_TTS_ENGINE_ADDRESS"),
            ({"SPEECHNEXUS_GATEWAY_GATEWAY_ID": "other-gateway"}, ASR_CONFIG_KEY),
            ({"SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES": "10.43.1.10"}, TTS_CONFIG_KEY),
        ):
            with self.subTest(overrides=overrides):
                result = self.stage(**overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertNotIn("12" * 32, result.stderr)
                self.assertEqual(list(self.output.iterdir()), [])

    def test_rejects_readable_or_missing_private_file_without_installing_any_files(self) -> None:
        endpoint = self.source / self.tts_endpoint
        endpoint.chmod(0o644)
        result = self.stage()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(self.tts_endpoint, result.stderr)
        self.assertEqual(list(self.output.iterdir()), [])
        endpoint.unlink()
        result = self.stage()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(self.tts_endpoint, result.stderr)
        self.assertEqual(list(self.output.iterdir()), [])
