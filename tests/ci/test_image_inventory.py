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
import unittest
from pathlib import Path
from types import ModuleType
from typing import Any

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

    def test_a_template_without_a_containerd_approval_is_refused(self) -> None:
        inventory = {"images": [INVENTORY["images"][1]]}
        problems = _checker().verify(inventory, TEMPLATES, OBSERVATIONS)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("no containerd approval", problems[0])


if __name__ == "__main__":
    unittest.main()
