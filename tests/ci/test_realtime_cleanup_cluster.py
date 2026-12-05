"""Exercise the opt-in cleanup Deployment renderer with synthetic inputs."""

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
SECRET_NAME = "realtime-cleanup-credentials"
DEPLOYMENT_ID = "deployment-two-host-asr"


class RealtimeCleanupClusterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.versions = self.workspace / "versions.env"
        self.versions.write_text(f"PYTHON_IMAGE={IMAGE}\n", encoding="utf-8")

    def render(
        self, *, deployment_id: str = DEPLOYMENT_ID, secret: str = SECRET_NAME
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(APP_PLANE / "render-realtime-cleanup.py"),
                "--versions-file",
                str(self.versions),
                "--deployment-id=" + deployment_id,
                "--credentials-secret=" + secret,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_default_app_plane_excludes_cleanup_worker(self) -> None:
        renderer = runpy.run_path(str(APP_PLANE / "render-manifests.py"))
        main = renderer["main"]
        version_names = {
            key
            for path in renderer["manifests"]()
            for key in renderer["placeholders"](path.read_text())
        }
        self.versions.write_text(
            "".join(f"{key}={IMAGE}\n" for key in sorted(version_names)), encoding="utf-8"
        )
        output = self.workspace / "default"
        with (
            patch.dict(main.__globals__, {"VERSIONS": self.versions, "OUTPUT": output}),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(main([]), 0)
        manifests = list(output.glob("*.yaml"))
        self.assertIn(output / "workers.yaml", manifests)
        self.assertTrue(
            all("--realtime-deployment-id" not in path.read_text() for path in manifests)
        )

    def test_worker_runs_the_cleanup_cli_with_its_own_database_identity(self) -> None:
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        deployment = json.loads(result.stdout)
        self.assertEqual(deployment["kind"], "Deployment")
        self.assertEqual(
            deployment["metadata"], {"name": "realtime-session-cleanup", "namespace": "speechnexus"}
        )
        spec = deployment["spec"]
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["strategy"], {"type": "Recreate"})
        self.assertEqual(spec["selector"]["matchLabels"], spec["template"]["metadata"]["labels"])
        pod = spec["template"]["spec"]
        self.assertFalse(pod["automountServiceAccountToken"])
        self.assertFalse(pod.get("hostNetwork", False))
        [container] = pod["containers"]
        self.assertEqual(container["image"], IMAGE)
        self.assertEqual(container["command"], ["speechnexus-lease-reconciler"])
        self.assertEqual(container["args"], ["--realtime-deployment-id", DEPLOYMENT_ID, "--watch"])
        self.assertNotIn("envFrom", container)
        self.assertEqual(
            container["env"],
            [
                {
                    "name": "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL",
                    "valueFrom": {
                        "secretKeyRef": {
                            "name": SECRET_NAME,
                            "key": "SPEECHNEXUS_REALTIME_CLEANUP_DATABASE_URL",
                        }
                    },
                }
            ],
        )

    def test_rejects_unsafe_arguments_and_requires_a_version(self) -> None:
        invalid_secret = self.render(secret="api/env")
        self.assertIn("--credentials-secret", invalid_secret.stderr)
        self.assertEqual(invalid_secret.returncode, 2)
        self.assertEqual(invalid_secret.stdout, "")
        invalid_id = self.render(deployment_id="$(OTHER_DEPLOYMENT)")
        self.assertIn("--deployment-id", invalid_id.stderr)
        self.assertEqual(invalid_id.returncode, 2)
        self.assertEqual(invalid_id.stdout, "")
        self.versions.write_text("", encoding="utf-8")
        missing_image = self.render()
        self.assertIn("PYTHON_IMAGE", missing_image.stderr)
        self.assertEqual(missing_image.returncode, 2)
        self.assertEqual(missing_image.stdout, "")


if __name__ == "__main__":
    unittest.main()
