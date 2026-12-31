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


# --- cross-plane dual-runtime paired inventory gate (WS-4 S2.3 / #1244) ----------

PYTHON_REFERENCE = "speechnexus-python:4e0fb74c-r1"
PYTHON_CONTAINERD_DIGEST = "sha256:" + "f6c1c4eb" + "1" * 56
PYTHON_DOCKER_DIGEST = "sha256:" + "b13954bc" + "2" * 56

PAIRED_PYTHON_INVENTORY: dict[str, Any] = {
    "schema": 1,
    "images": [
        {
            "unit": "api / workers / migrate (k3s)",
            "reference": PYTHON_REFERENCE,
            "runtime": "containerd",
            "digest_kind": "containerd_manifest",
            "digest": PYTHON_CONTAINERD_DIGEST,
            "observed_from": "pod/api status.containerStatuses[0].imageID",
        },
        {
            "unit": "gateway / binding-disable-worker (docker)",
            "reference": PYTHON_REFERENCE,
            "runtime": "docker",
            "digest_kind": "docker_config",
            "digest": PYTHON_DOCKER_DIGEST,
            "observed_from": "docker image inspect .Id",
        },
    ],
}
PAIRED_PYTHON_OBSERVATIONS: dict[str, dict[str, str]] = {
    PYTHON_REFERENCE: {
        "containerd": PYTHON_CONTAINERD_DIGEST,
        "docker": PYTHON_DOCKER_DIGEST,
    }
}


class PairedRuntimeInventoryTests(unittest.TestCase):
    def test_committed_inventory_passes_offline_schema_and_paired_runtime_gate(self) -> None:
        checker = _checker()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = checker.main(["--check-inventory"])
        self.assertEqual(code, 0, (out.getvalue(), err.getvalue()))
        self.assertIn("paired runtime invariants verified", out.getvalue())

        committed = checker.load_json(ROOT / "deploy/cluster/image-inventory.json")
        python_rows = [
            entry
            for entry in committed["images"]
            if checker.requires_paired_runtimes(entry["reference"])
        ]
        self.assertGreaterEqual(len(python_rows), 2)
        by_ref: dict[str, dict[str, dict[str, Any]]] = {}
        for row in python_rows:
            by_ref.setdefault(checker.normalize_reference(row["reference"]), {})[row["runtime"]] = (
                row
            )
        for ref, runtimes in by_ref.items():
            self.assertEqual(set(runtimes), {"containerd", "docker"}, ref)
            self.assertIn(runtimes["containerd"]["digest_kind"], checker.DIGEST_KINDS["containerd"])
            self.assertIn(runtimes["docker"]["digest_kind"], checker.DIGEST_KINDS["docker"])
            self.assertNotEqual(runtimes["containerd"]["digest"], runtimes["docker"]["digest"])

    def test_paired_speechnexus_python_entries_pass_when_both_runtimes_match(self) -> None:
        self.assertEqual(
            _checker().verify(
                PAIRED_PYTHON_INVENTORY, {"templates": []}, PAIRED_PYTHON_OBSERVATIONS
            ),
            [],
        )

    def test_missing_docker_half_of_speechnexus_python_turns_red(self) -> None:
        checker = _checker()
        only_containerd = {
            "schema": 1,
            "images": [PAIRED_PYTHON_INVENTORY["images"][0]],
        }
        problems = checker.verify(
            only_containerd,
            {"templates": []},
            {PYTHON_REFERENCE: {"containerd": PYTHON_CONTAINERD_DIGEST}},
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(PYTHON_REFERENCE, problems[0])
        self.assertIn("missing docker", problems[0])

        committed_problems = checker.verify_committed_inventory(only_containerd, {"templates": []})
        self.assertTrue(
            any("missing docker" in item for item in committed_problems),
            committed_problems,
        )

    def test_missing_containerd_half_of_speechnexus_python_turns_red(self) -> None:
        checker = _checker()
        only_docker = {
            "schema": 1,
            "images": [PAIRED_PYTHON_INVENTORY["images"][1]],
        }
        problems = checker.verify(
            only_docker,
            {"templates": []},
            {PYTHON_REFERENCE: {"docker": PYTHON_DOCKER_DIGEST}},
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(PYTHON_REFERENCE, problems[0])
        self.assertIn("missing containerd", problems[0])

    def test_trimmed_speechnexus_python_variant_requires_paired_runtimes(self) -> None:
        slim_ref = "ghcr.io/hrygo/speechnexus-python-slim:4e0fb74c-r1"
        only_containerd = {
            "schema": 1,
            "images": [
                dict(PAIRED_PYTHON_INVENTORY["images"][0], reference=slim_ref),
            ],
        }
        problems = _checker().verify(
            only_containerd,
            {"templates": []},
            {slim_ref: {"containerd": PYTHON_CONTAINERD_DIGEST}},
        )
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(slim_ref, problems[0])
        self.assertIn("missing docker", problems[0])

    def test_mutating_either_runtime_digest_of_speechnexus_python_turns_red(self) -> None:
        checker = _checker()
        mutated = "sha256:" + "9" * 64
        for idx, runtime in ((0, "containerd"), (1, "docker")):
            with self.subTest(runtime=runtime):
                images = [dict(row) for row in PAIRED_PYTHON_INVENTORY["images"]]
                images[idx]["digest"] = mutated
                problems = checker.verify(
                    {"schema": 1, "images": images},
                    {"templates": []},
                    PAIRED_PYTHON_OBSERVATIONS,
                )
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(f"{PYTHON_REFERENCE} ({runtime})", problems[0])
                self.assertIn(mutated, problems[0])

    def test_ci_guards_workflow_runs_offline_inventory_check(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("python deploy/images/verify-image-inventory.py --check-inventory", workflow)
