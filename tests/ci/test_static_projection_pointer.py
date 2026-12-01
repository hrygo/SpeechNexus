"""The operator-facing pointer from the static projection to the live routes must resolve.

`/v1/models` reports a static projection (``engine_ready=false``,
``admission_state=unavailable``), and #1346/#863 both came from someone reading it as a
live verdict. The runbook now sends readers to three real surfaces instead. A pointer in
prose rots the moment a route is renamed, so this test resolves the route the runbook
names against the frozen contract: renaming ``/v1/nexus/jobs/admission-readiness`` or
editing the runbook away from it turns this red instead of leaving operators with a dead
address.

Mutation that must turn it red: change the runbook's route text, or rename the path in
``contracts/speech-openapi.yaml``.
"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNBOOK = ROOT / "docs/operations/runtime-health.md"
CONTRACT = ROOT / "contracts/speech-openapi.yaml"

LIVE_ROUTES = ("/v1/nexus/jobs/admission-readiness",)


class StaticProjectionPointerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runbook = RUNBOOK.read_text(encoding="utf-8")
        self.contract = CONTRACT.read_text(encoding="utf-8")

    def test_the_runbook_says_the_projection_is_static(self) -> None:
        self.assertIn("静态投影，不随运行态变化", self.runbook)

    def test_the_runbook_says_what_false_does_not_mean(self) -> None:
        self.assertIn("不是**引擎故障", self.runbook)

    def test_every_live_route_the_runbook_names_exists_in_the_contract(self) -> None:
        for route in LIVE_ROUTES:
            with self.subTest(route=route):
                self.assertIn(route, self.runbook)
                self.assertIn(f"{route}:", self.contract)


if __name__ == "__main__":
    unittest.main()
