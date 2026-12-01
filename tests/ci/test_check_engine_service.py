"""The Service must select the generation the ledger calls current.

`engine-asr-1` is stable as a *name*; whether it points at the current generation is a
separate fact, and today a selector left on an old generation (or matching nothing) has
no symptom of its own -- executions route to a retired Pod, or the hop is simply empty
while every manifest looks right. The check reads three facts and refuses when they
disagree, so the injection is the point of this file: a wrong generation, an empty
selection and a stale address are each shown turning it red.

The cluster is never contacted here: `--cluster-facts` takes a recorded JSON document,
which is also how the same check runs on a host without a live cluster.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "scripts/dev-env/check-engine-service.py"

ENDPOINT = {
    "protocol": "vllm_api_key_v1",
    "target": {
        "host_node_id": "node-megacube-1",
        "gateway_id": "gateway-megacube-1",
        "pool_id": "asr-batch",
        "instance_id": "instance-asr-1",
        "instance_generation": 11,
        "binding_revision_id": "mbrev-0123456789abcdef0123456789abcdef",
    },
    "address": "10.43.25.107",
    "port": 18190,
    "served_model": "qwen3-asr-1.7b",
    "bearer_token": "synthetic-token-0001",
}

SERVICE = {
    "items": [
        {
            "metadata": {"name": "engine-asr-1"},
            "spec": {
                "clusterIP": "10.43.25.107",
                "selector": {"speechnexus.io/instance-id": "instance-asr-1"},
            },
        }
    ]
}


def _slices(*pod_names: str, ready: bool = True) -> dict[str, object]:
    return {
        "items": [
            {
                "metadata": {"name": "engine-asr-1-synthetic"},
                "endpoints": [
                    {
                        "conditions": {"ready": ready},
                        "targetRef": {"kind": "Pod", "name": name},
                    }
                    for name in pod_names
                ],
            }
        ]
    }


class EngineServiceGenerationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(tempfile.mkdtemp())
        self.endpoint = self.directory / "gateway-file-asr-endpoint.json"
        self.endpoint.write_text(json.dumps(ENDPOINT), encoding="utf-8")
        self.facts = self.directory / "cluster-facts.json"

    def _facts(
        self, *, service: dict[str, object] | None = None, endpoints: dict[str, object]
    ) -> None:
        self.facts.write_text(
            json.dumps(
                {"service": SERVICE if service is None else service, "endpointslices": endpoints}
            ),
            encoding="utf-8",
        )

    def _run(self, *extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(CHECKER),
                "--endpoint-file",
                str(self.endpoint),
                "--cluster-facts",
                str(self.facts),
                *extra,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_current_generation_passes(self) -> None:
        self._facts(endpoints=_slices("engine-instance-asr-1-11"))

        result = self._run()

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("generation 11", result.stdout)

    def test_an_old_generation_is_named_red(self) -> None:
        self._facts(endpoints=_slices("engine-instance-asr-1-10"))

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("generation 10", result.stderr)
        self.assertIn("current generation is 11", result.stderr)

    def test_a_selector_matching_nothing_is_red(self) -> None:
        self._facts(endpoints=_slices())

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("selects no Pods", result.stderr)

    def test_two_generations_behind_one_service_is_red(self) -> None:
        self._facts(endpoints=_slices("engine-instance-asr-1-10", "engine-instance-asr-1-11"))

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("2 generations", result.stderr)

    def test_a_not_ready_endpoint_is_not_counted_as_selected(self) -> None:
        self._facts(endpoints=_slices("engine-instance-asr-1-11", ready=False))

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("selects no Pods", result.stderr)

    def test_direct_mode_requires_the_rendered_address_to_be_the_cluster_ip(self) -> None:
        document = {**ENDPOINT, "address": "10.43.25.108"}
        self.endpoint.write_text(json.dumps(document), encoding="utf-8")
        self._facts(endpoints=_slices("engine-instance-asr-1-11"))

        result = self._run("--mode", "direct")

        self.assertEqual(result.returncode, 1)
        self.assertIn("10.43.25.108", result.stderr)
        self.assertIn("10.43.25.107", result.stderr)

    def test_a_loopback_hop_is_now_a_disagreement(self) -> None:
        """The shim's loopback is no longer a tolerated hop: it is a wrong address."""
        loopback = json.loads(json.dumps(ENDPOINT))
        loopback["address"] = "127.0.0.1"
        self.endpoint.write_text(json.dumps(loopback), encoding="utf-8")
        self._facts(endpoints=_slices("engine-instance-asr-1-11"))

        result = self._run()

        self.assertEqual(result.returncode, 1)
        self.assertIn("127.0.0.1", result.stderr)
        self.assertIn("10.43.25.107", result.stderr)
        self.assertIn("re-render and restart the gateway", result.stderr)

    def test_shim_mode_is_refused_with_an_explanation(self) -> None:
        """Asking for the removed mode must fail instead of reporting a pass.

        If it returned 0 the runbook cross-check would go green while the gateway dialled
        a port nothing listens on.
        """
        self._facts(endpoints=_slices("engine-instance-asr-1-11"))

        result = self._run("--mode", "shim")

        self.assertEqual(result.returncode, 2)
        self.assertIn("removed", result.stderr)
        self.assertIn("--mode direct", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_an_unreadable_kubectl_is_a_named_failure(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                str(CHECKER),
                "--endpoint-file",
                str(self.endpoint),
                "--kubectl",
                "definitely-not-kubectl",
            ],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 1)
        self.assertIn("FAILED", result.stderr)


if __name__ == "__main__":
    unittest.main()
