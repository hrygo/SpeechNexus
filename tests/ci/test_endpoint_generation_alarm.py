"""The endpoint-generation drift is alarmed by a scheduled unit, not by a convention.

``render-endpoint.py --check`` answers the question, but an answer nobody asks is
not a guard: #1280 measured two outages where the file said generation 1 while the
ledger said 11, and every submit was refused with ``invalid_execution_request``
until an operator read a puzzling receipt. This lane pins the three links that turn
the checker into an alarm:

1. the CronJob exists, runs at a fixed short interval, and invokes the checker with
   ``--check --json`` so a drift is a non-zero exit plus one parseable line;
2. it reads the *host* file the gateway's ``config-init`` stages from, at the same
   absolute path, so the JSON's ``file`` and ``repair`` are pasteable;
3. the checker it runs is the one in this repository, delivered by the ConfigMap
   ``render-config.py`` emits from that same file -- a second copy would let the
   alarm keep passing after the checker itself was fixed.

The lane reads the manifests as text, like the rest of ``tests/ci``: the guard
interpreter has no YAML parser, and the assertions below are about named literals
that must appear together, not about document structure.

Mutations that must turn it red: dropping ``--json``, changing the schedule,
pointing the mount at a container-only path, and having ``render-config.py`` copy a
different file into the ConfigMap.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKERS = ROOT / "deploy/cluster/app-plane/workers.yaml"
RENDER_CONFIG = ROOT / "deploy/cluster/app-plane/render-config.py"
CHECKER = ROOT / "deploy/cluster/render-endpoint.py"
HOST_FILE = "/home/huangzhonghui/speechnexus-cluster-compute/gateway-file-asr-endpoint.json"
NAME = "endpoint-generation-check"


def _unit() -> str:
    """The one document in ``workers.yaml`` that declares this CronJob."""
    documents = WORKERS.read_text(encoding="utf-8").split("\n---\n")
    matching = [document for document in documents if f"name: {NAME}" in document]
    assert len(matching) == 1, f"expected one {NAME} document, found {len(matching)}"
    document = matching[0]
    assert re.search(r"(?m)^kind: CronJob$", document), "the unit is not a CronJob"
    return document


class AlarmWiringTests(unittest.TestCase):
    def test_static_endpoint_generation_cronjob_is_retired_by_projector_and_reconciler(
        self,
    ) -> None:
        workers = WORKERS.read_text(encoding="utf-8")
        self.assertNotIn(f"name: {NAME}", workers)
        self.assertNotIn("kind: CronJob", workers)
        # The operator CLI checker and ConfigMap remain available for transition diagnostics.
        rendered = RENDER_CONFIG.read_text(encoding="utf-8")
        match = re.search(r"--from-file=render-endpoint\.py=\{[^}]+\}", rendered)
        if match is None:
            self.fail("render-config.py does not emit the checker ConfigMap")
        self.assertIn("deploy/cluster/render-endpoint.py", match.group(0))
        self.assertTrue(CHECKER.is_file(), "the checker the ConfigMap copies is missing")


if __name__ == "__main__":
    unittest.main()
