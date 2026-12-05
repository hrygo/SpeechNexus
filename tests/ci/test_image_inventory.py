"""A digest belongs to a runtime: the deployment-time check must name the disagreement.

#1244 measured the same bytes twice on MegaCube: docker reports
``sha256:61cc94fe…b10765`` (config digest) and containerd reports
``sha256:c8c5b698…78cd`` (manifest digest) for ``local/qwen3-asr-vllm:0.28.0-arm64``.
An approved ``image_digest`` is therefore "approved for one runtime", and the template's
value must be the one **that** runtime reports.

#1273 asks for that disagreement to surface at deployment time instead of as a
``quarantined`` prepare. These cases hold the checker to it: the red case is the real
mishap -- a template carrying the docker config digest while the engine runs under
containerd -- and the message must print both digests.

Mutations that must turn it red: dropping the template/inventory comparison, dropping
the runtime-observed comparison, or accepting any ``digest_kind`` for a runtime.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "deploy/images/verify-image-inventory.py"

DOCKER_DIGEST = "sha256:" + "61cc94fe" + "0" * 56
CONTAINERD_DIGEST = "sha256:" + "c8c5b698" + "0" * 56
REFERENCE = "local/qwen3-asr-vllm:0.28.0-arm64"

INVENTORY: dict[str, Any] = {
    "schema": 1,
    "images": [
        {
            "unit": "engine (k3s)",
            "reference": REFERENCE,
            "runtime": "containerd",
            "digest_kind": "containerd_manifest",
            "digest": CONTAINERD_DIGEST,
            "observed_from": "pod/engine status.containerStatuses[0].imageID",
        },
        {
            "unit": "engine (docker, archived)",
            "reference": REFERENCE,
            "runtime": "docker",
            "digest_kind": "docker_config",
            "digest": DOCKER_DIGEST,
            "observed_from": "docker image inspect .Id",
        },
    ],
}
TEMPLATES: dict[str, Any] = {
    "templates": [
        {
            "template_id": "template-asr-1.7b",
            "image_reference": REFERENCE,
            "image_digest": CONTAINERD_DIGEST,
        }
    ]
}
OBSERVATIONS: dict[str, dict[str, str]] = {
    REFERENCE: {"containerd": CONTAINERD_DIGEST, "docker": DOCKER_DIGEST}
}


def _checker() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sn_verify_image_inventory", CHECKER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ImageInventoryTests(unittest.TestCase):
    def test_every_approved_digest_matches_its_runtime(self) -> None:
        self.assertEqual(_checker().verify(INVENTORY, TEMPLATES, OBSERVATIONS), [])

    def test_template_carrying_the_docker_digest_is_named_with_both_values(self) -> None:
        templates = {
            "templates": [
                dict(TEMPLATES["templates"][0], image_digest=DOCKER_DIGEST),
            ]
        }
        problems = _checker().verify(INVENTORY, templates, OBSERVATIONS)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("template-asr-1.7b", problems[0])
        self.assertIn(DOCKER_DIGEST, problems[0])
        self.assertIn(CONTAINERD_DIGEST, problems[0])
        self.assertIn("docker config digest", problems[0])

    def test_a_runtime_reporting_another_digest_is_named_with_both_values(self) -> None:
        observations = {REFERENCE: {"containerd": "sha256:" + "f" * 64, "docker": DOCKER_DIGEST}}
        problems = _checker().verify(INVENTORY, TEMPLATES, observations)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("the runtime reports sha256:" + "f" * 64, problems[0])
        self.assertIn(CONTAINERD_DIGEST, problems[0])

    def test_an_image_the_runtime_never_reported_is_unverified_not_passed(self) -> None:
        problems = _checker().verify(INVENTORY, TEMPLATES, {})
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(any("never reported this image" in problem for problem in problems))

    def test_a_digest_kind_that_contradicts_its_runtime_is_refused(self) -> None:
        inventory = {
            "images": [
                dict(INVENTORY["images"][0], digest_kind="docker_config"),
            ]
        }
        problems = _checker().verify(inventory, {"templates": []}, OBSERVATIONS)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("digest_kind is 'docker_config'", problems[0])
        self.assertIn("containerd_manifest", problems[0])

    def test_a_fully_qualified_cluster_name_matches_the_short_inventory_name(self) -> None:
        qualified = "docker.io/library/" + REFERENCE
        observations = {qualified: {"containerd": CONTAINERD_DIGEST, "docker": DOCKER_DIGEST}}
        self.assertEqual(_checker().verify(INVENTORY, TEMPLATES, observations), [])

    def test_one_matching_pod_cannot_hide_another_image_id_under_the_same_tag(self) -> None:
        observations = {
            REFERENCE: {"containerd": [CONTAINERD_DIGEST], "docker": DOCKER_DIGEST},
            "docker.io/library/" + REFERENCE: {"containerd": [DOCKER_DIGEST]},
        }
        problems = _checker().verify(INVENTORY, TEMPLATES, observations)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(DOCKER_DIGEST, problems[0])
        self.assertIn(CONTAINERD_DIGEST, problems[0])

    def test_live_runtime_ids_use_running_containers_and_active_pod_init_images(self) -> None:
        inventory = {
            "images": [
                dict(INVENTORY["images"][0], digest_kind="containerd_pod_image_id"),
                dict(INVENTORY["images"][1], digest_kind="docker_image_id"),
            ],
        }
        document = {
            "items": [
                {
                    "spec": {"initContainers": [{"name": "init", "image": REFERENCE}]},
                    "status": {
                        "phase": "Running",
                        "initContainerStatuses": [
                            {
                                "name": "init",
                                "imageID": f"docker.io/alias@{CONTAINERD_DIGEST}",
                            }
                        ],
                    },
                }
            ],
        }
        checker = _checker()
        with mock.patch.object(
            checker,
            "_run",
            side_effect=[
                "target",
                json.dumps(document),
                "one",
                f"{REFERENCE} {DOCKER_DIGEST}",
            ],
        ) as run:
            observations = checker.live_observations(
                inventory, "speechnexus", expected_context="target"
            )
        self.assertFalse(any("image" in call.args[0] for call in run.call_args_list))
        self.assertEqual(checker.verify(inventory, TEMPLATES, observations), [])

    def test_a_template_without_a_containerd_approval_is_refused(self) -> None:
        inventory = {"images": [INVENTORY["images"][1]]}
        problems = _checker().verify(inventory, TEMPLATES, OBSERVATIONS)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("no containerd approval", problems[0])


if __name__ == "__main__":
    unittest.main()


# --- the live check names the cluster it observes (#1274 / S4) -------------------


class LiveContextTests(unittest.TestCase):
    """``--live`` refuses before observing unless kubectl targets the named context.

    A local kubeconfig can point at ``docker-desktop`` while the deployment lives in
    another cluster; a live observation is then an answer about the wrong objects. The
    guard is asserted *before* any runtime call, so the red case also proves nothing was
    inspected: the stub ``kubectl`` records every invocation, and a refusal leaves
    exactly the one ``config current-context`` read behind.
    """

    def _stub_cluster(self, directory: Path, *, context: str) -> tuple[Path, Path]:
        """A fake ``kubectl``: answers the context, then Pod JSON, logging every call."""
        log = directory / "kubectl.log"
        script = directory / "kubectl"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$*" >> "{log}"\n'
            'if [ "$1" = "config" ]; then\n'
            f'  echo "{context}"\n'
            "  exit 0\n"
            "fi\n"
            "echo '{\"items\": []}'\n"
        )
        script.chmod(0o755)
        # The inventory may also approve a docker-runtime image; stub ``docker`` so
        # the test never asks the host daemon what it has.
        docker = directory / "docker"
        docker.write_text(f"#!/bin/sh\necho sha256:{'0' * 64}\n")
        docker.chmod(0o755)
        return script, log

    def _run_with_stub(
        self, directory: Path, *, context: str, args: list[str]
    ) -> tuple[int, str, str, list[str]]:
        _script, log = self._stub_cluster(directory, context=context)
        env = dict(os.environ, PATH=f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
        with mock.patch.dict(os.environ, env, clear=True):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = _checker().main(
                    [
                        "--live",
                        "--expect-context",
                        "cluster-expected",
                        "--inventory",
                        str(ROOT / "deploy/cluster/image-inventory.json"),
                        "--templates",
                        str(ROOT / "deploy/cluster/compute/approved-templates.json"),
                        *args,
                    ]
                )
        calls = log.read_text().splitlines() if log.exists() else []
        return code, out.getvalue(), err.getvalue(), calls

    def test_a_wrong_context_is_refused_before_anything_is_observed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            code, out, err, calls = self._run_with_stub(
                Path(raw), context="docker-desktop", args=[]
            )
        self.assertEqual(code, 2, (out, err))
        self.assertIn("docker-desktop", err)
        self.assertIn("cluster-expected", err)
        self.assertIn("nothing was observed", err)
        # Zero writes and zero observations: the only kubectl call is the context read.
        self.assertEqual(calls, ["config current-context"])

    def test_the_expected_context_lets_the_live_check_proceed(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            code, out, err, calls = self._run_with_stub(
                Path(raw), context="cluster-expected", args=[]
            )
        # An empty Pod list reports every approved image as unverified, so the code is
        # the mismatch exit -- the point is that the guard let the observation happen.
        self.assertEqual(code, 1, (out, err))
        self.assertEqual(calls[0], "config current-context")
        self.assertIn("-n speechnexus get pods -o json", calls[1])

    def test_live_without_expect_context_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            _script, log = self._stub_cluster(directory, context="cluster-expected")
            env = dict(os.environ, PATH=f"{directory}{os.pathsep}{os.environ.get('PATH', '')}")
            with mock.patch.dict(os.environ, env, clear=True):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = _checker().main(["--live", "--namespace", "speechnexus"])
            calls = log.read_text().splitlines() if log.exists() else []
            message = err.getvalue()
        self.assertEqual(code, 2, (out.getvalue(), message))
        self.assertIn("--expect-context", message)
        self.assertEqual(calls, [])
