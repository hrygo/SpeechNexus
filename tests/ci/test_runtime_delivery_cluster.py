"""Exercise the opt-in runtime-delivery manifest renderer without a cluster."""

from __future__ import annotations

import io
import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

APP_PLANE = Path(__file__).resolve().parents[2] / "deploy/cluster/app-plane"
IMAGE = "registry.test/speechnexus-python:revision"
OPTIONS = {
    "--worker-node-id": "node-app-1",
    "--target-node-id": "node-compute-1",
    "--database-schema": "speech",
    "--controller-address": "10.43.0.210",
    "--controller-port": "18443",
    "--credentials-secret": "delivery-credentials-1",
}


class RuntimeDeliveryClusterTests(unittest.TestCase):
    def setUp(self) -> None:
        workspace = self.enterContext(tempfile.TemporaryDirectory())
        self.workspace = Path(workspace)
        self.versions = self.workspace / "versions.env"
        self.versions.write_text(f"PYTHON_IMAGE={IMAGE}\n", encoding="utf-8")

    def invoke(
        self, options: dict[str, str], *flags: str, renderer: str = "render-runtime-delivery.py"
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(APP_PLANE / renderer),
                "--versions-file",
                str(self.versions),
                *(part for pair in options.items() for part in pair),
                *flags,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_managed_renewal_cronjob_uses_the_scoped_production_entry(self) -> None:
        values = {
            "--name": "managed-renew-asr",
            "--target-node-id": "node-compute-1",
            "--instance-id": "instance-asr-realtime",
            "--pool-id": "asr-realtime",
            "--database-schema": "speech",
            "--controller-endpoint": "10.43.0.210:18443",
            "--gateway-endpoint": "192.168.8.42:18444",
            "--credentials-secret": "managed-renewal-credentials",
        }
        renderer = "render-managed-readiness-renewal.py"
        response = self.invoke(values, "--ca-config-map", "renewal-cas", renderer=renderer)
        self.assertEqual(response.returncode, 0, response.stderr)
        manifest = json.loads(response.stdout)
        self.assertEqual(manifest["kind"], "CronJob")
        spec = manifest["spec"]
        self.assertEqual((spec["schedule"], spec["concurrencyPolicy"]), ("*/5 * * * *", "Forbid"))
        pod = spec["jobTemplate"]["spec"]["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse(pod.get("hostNetwork", False))
        container = pod["containers"][0]
        self.assertEqual(container["command"], ["speechnexus-renew-managed-readiness"])
        self.assertEqual(container["image"], IMAGE)
        args = container["args"]
        self.assertEqual(
            dict(zip(args[::2], args[1::2], strict=True)),
            {
                "--database-schema": "speech",
                "--target-node-id": "node-compute-1",
                "--current-instance-id": "instance-asr-realtime",
                "--pool-id": "asr-realtime",
                "--controller-address": "10.43.0.210",
                "--controller-port": "18443",
                "--gateway-url": "https://192.168.8.42:18444",
                "--controller-ca-file": "/etc/speechnexus/readiness-ca/controller-ca.crt",
                "--gateway-ca-file": "/etc/speechnexus/readiness-ca/gateway-ca.crt",
            },
        )
        credentials = {item["name"]: item["valueFrom"]["secretKeyRef"] for item in container["env"]}
        self.assertNotIn("envFrom", container)
        self.assertEqual(
            credentials,
            {
                variable: {"name": "managed-renewal-credentials", "key": key}
                for variable, key in {
                    "SPEECHNEXUS_MANAGED_RENEWAL_DATABASE_URL": "database-url",
                    "SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN": "controller-token",
                    "SPEECHNEXUS_MANAGED_RENEWAL_GATEWAY_TOKEN": "gateway-token",
                }.items()
            },
        )
        self.assertEqual(pod["volumes"][0]["configMap"]["name"], "renewal-cas")
        invalid = self.invoke({**values, "--gateway-endpoint": "1.1.1.1:18444"}, renderer=renderer)
        self.assertNotEqual(invalid.returncode, 0)
        self.assertEqual(invalid.stdout, "")
        self.assertIn("--gateway-endpoint", invalid.stderr)

    def test_default_app_plane_does_not_render_the_optional_worker(self) -> None:
        renderer = runpy.run_path(str(APP_PLANE / "render-manifests.py"))
        main = renderer["main"]
        files = renderer["manifests"]()
        self.versions.write_text(
            "".join(
                f"{variable}={IMAGE}\n"
                for variable in {
                    key for path in files for key in renderer["placeholders"](path.read_text())
                }
            ),
            encoding="utf-8",
        )
        output = self.workspace / "rendered"
        with (
            patch.dict(main.__globals__, {"VERSIONS": self.versions, "OUTPUT": output}),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main([]), 0)
        self.assertTrue((output / "workers.yaml").exists())
        self.assertFalse(
            any(
                "speechnexus-runtime-delivery-worker" in path.read_text()
                for path in output.iterdir()
            )
        )

    def test_manifest_starts_the_real_worker_with_only_its_own_secret_keys(self) -> None:
        result = self.invoke(OPTIONS, "--ca-config-map", "controller-ca")
        self.assertEqual(result.returncode, 0, result.stderr)
        deployment = json.loads(result.stdout)
        self.assertEqual(deployment["metadata"]["namespace"], "speechnexus")
        self.assertEqual(deployment["kind"], "Deployment")
        spec = deployment["spec"]
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["strategy"]["type"], "Recreate")
        pod = spec["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse(pod.get("hostNetwork", False))
        container = pod["containers"][0]
        self.assertEqual(container["image"], IMAGE)
        self.assertEqual(container["command"], ["speechnexus-runtime-delivery-worker"])
        self.assertNotIn("envFrom", container)
        self.assertNotIn("readinessProbe", container)
        env = {item["name"]: item for item in container["env"]}
        self.assertEqual(env["SPEECHNEXUS_PROCESS_ROLE"]["value"], "job-worker")
        self.assertEqual(env["SPEECHNEXUS_NODE_ID"]["value"], "node-app-1")
        self.assertEqual(
            env["SPEECHNEXUS_INSTANCE_ID"]["valueFrom"]["fieldRef"]["fieldPath"], "metadata.uid"
        )
        prefix = "SPEECHNEXUS_RUNTIME_DELIVERY_"
        for field, expected in {
            "TARGET_NODE_ID": "node-compute-1",
            "CONTROLLER_ADDRESS": "10.43.0.210",
            "CONTROLLER_PORT": "18443",
            "DATABASE_SCHEMA": "speech",
        }.items():
            self.assertEqual(env[prefix + field]["value"], expected)
        for field, key in {
            "DATABASE_URL": "database-url",
            "CONTROLLER_TOKEN": "controller-token",
        }.items():
            self.assertNotIn("value", env[prefix + field])
            self.assertEqual(
                env[prefix + field]["valueFrom"]["secretKeyRef"],
                {"name": "delivery-credentials-1", "key": key, "optional": False},
            )
        self.assertEqual(env[prefix + "CA_FILE"]["value"], "/etc/speechnexus/controller-tls/ca.crt")
        self.assertTrue(container["volumeMounts"][0]["readOnly"])
        self.assertEqual(
            pod["volumes"][0]["configMap"],
            {"name": "controller-ca", "items": [{"key": "ca.crt", "path": "ca.crt"}]},
        )

    def test_workers_for_different_target_nodes_have_distinct_selectors(self) -> None:
        first = json.loads(self.invoke(OPTIONS).stdout)
        second = json.loads(self.invoke(OPTIONS | {"--target-node-id": "node-compute-2"}).stdout)
        self.assertNotEqual(first["metadata"]["name"], second["metadata"]["name"])
        self.assertNotEqual(first["spec"]["selector"], second["spec"]["selector"])
        info = first["spec"]["template"]["spec"]
        self.assertNotIn("volumes", info)
        self.assertNotIn(
            "SPEECHNEXUS_RUNTIME_DELIVERY_CA_FILE",
            {env["name"] for env in info["containers"][0]["env"]},
        )

    def test_missing_required_config_refuses_before_emitting_a_manifest(self) -> None:
        for missing in OPTIONS:
            with self.subTest(missing=missing):
                result = self.invoke(
                    {key: value for key, value in OPTIONS.items() if key != missing}
                )
                self.assertEqual(result.returncode, 2)
                self.assertIn(missing, result.stderr)
                self.assertEqual(result.stdout, "")
        self.versions.write_text("PYTHON_IMAGE=\n", encoding="utf-8")
        no_image = self.invoke(OPTIONS)
        self.assertEqual(no_image.returncode, 2)
        self.assertIn("PYTHON_IMAGE", no_image.stderr)
        self.assertEqual(no_image.stdout, "")

    def test_unusable_controller_address_or_port_refuses_before_emitting(self) -> None:
        for field, value in (
            ("--controller-address", "http://10.43.0.210"),
            ("--controller-address", "runtime-delivery-controller"),
            ("--controller-address", "127.0.0.1"),
            ("--controller-address", "8.8.8.8"),
            ("--controller-port", "65536"),
        ):
            with self.subTest(field=field, value=value):
                result = self.invoke(OPTIONS | {field: value})
                self.assertEqual(result.returncode, 2)
                self.assertIn(field, result.stderr)
                self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
