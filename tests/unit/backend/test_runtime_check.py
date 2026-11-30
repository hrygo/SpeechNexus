"""The runtime check reports one verdict per check and never invents a second rule.

Every check here delegates to the module that owns its judgement, so each case below
holds that wiring together: build the fact the owner would report, and the check must
name the object and offer the recovery the owner already knows. Mutations that must
turn these red: dropping a check from ``main``, deciding a problem without consulting
the reader, or turning a clean platform into a problem (the "healthy" case guards
against a check that is merely always red).
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from speechnexus_backend import runtime_check
from speechnexus_backend.speech.domain.quarantine_visibility import (
    QUARANTINE_RELEASE_COMMAND,
    QuarantinedLease,
)

ROOT = Path(__file__).resolve().parents[3]


def _lease(**overrides: Any) -> QuarantinedLease:
    values: dict[str, Any] = {
        "lease_id": "lease-1",
        "operation_id": "job-1",
        "attempt_id": "attempt-1",
        "instance_id": "instance-asr-1",
        "instance_generation": 3,
        "reserved_slots": 1,
        "observed_at_us": 1_700_000_000_000_000,
    }
    values.update(overrides)
    return QuarantinedLease(**values)


class _FakeCursor:
    """A cursor the owner's reader can execute against; it returns canned rows."""

    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []

    def execute(self, query: str, parameters: object = ()) -> _FakeCursor:
        del query, parameters
        return self

    def fetchall(self) -> list[dict[str, Any]]:
        return self.rows

    def fetchmany(self, size: int) -> list[dict[str, Any]]:
        return self.rows[:size]


def _healthy_host_facts() -> dict[str, Any]:
    """The values the operator host holds when both faces run the approved images."""
    versions = (
        "REPO_SHA=72986f61\n"
        "PYTHON_IMAGE=speechnexus-python:72986f61-r1\n"
        # render_compute owns the compute-face values and reads these two.
        "ASR_MODEL_DIR=/models/qwen3-asr\n"
        "ENGINE_ADDRESS=10.43.25.107:18190\n"
    )
    compose = (
        "SPEECHNEXUS_REGISTRATION_DATABASE_URL=postgresql://x\n"
        "SPEECHNEXUS_GATEWAY_CONTROL_DATABASE_URL=postgresql://y\n"
        "SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL=postgresql://z\n"
        "SPEECHNEXUS_DISABLE_DATABASE_URL=postgresql://d\n"
        "SPEECHNEXUS_DISABLE_SETTLEMENT_DATABASE_URL=postgresql://e\n"
        "SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL=credential\n"
        "MINIO_ROOT_USER=minio\n"
        "MINIO_ROOT_PASSWORD=secret\n"
    )
    compute = (
        "PYTHON_IMAGE=speechnexus-python:72986f61-r1\n"
        "CONTROLLER_IMAGE=speechnexus-node-controller:72986f61\n"
    )
    return {
        "versions_env": versions,
        "compose_env": compose,
        "compute_env": compute,
        "app_pods": {
            "items": [
                {
                    "metadata": {"name": "api-abc"},
                    "spec": {
                        "containers": [
                            {
                                "name": "api",
                                "image": "speechnexus-python:72986f61-r1",
                            }
                        ]
                    },
                }
            ]
        },
        "compute_containers": [
            {"Names": "gateway", "Image": "speechnexus-python:72986f61-r1"},
            {"Names": "controller", "Image": "speechnexus-node-controller:72986f61"},
        ],
        "inventory": {
            "images": [
                {
                    "reference": "speechnexus-python:72986f61-r1",
                    "runtime": "containerd",
                    "digest_kind": "containerd_manifest",
                    "digest": "sha256:" + "a" * 64,
                }
            ]
        },
        "templates": {
            "templates": [
                {
                    "template_id": "template-asr",
                    "image_reference": "speechnexus-python:72986f61-r1",
                    "image_digest": "sha256:" + "a" * 64,
                }
            ]
        },
        "observations": {"speechnexus-python:72986f61-r1": {"containerd": "sha256:" + "a" * 64}},
        "expect_context": "megacube",
    }


class QuarantineCheckTests(unittest.TestCase):
    def test_a_quarantined_lease_is_named_with_its_instance_generation_and_command(self) -> None:
        result = runtime_check.check_quarantine(
            _FakeCursor(),
            read_leases=lambda cursor: (_lease(),),
            count_attempts=lambda cursor: 1,
        )
        self.assertEqual(result.status, "problem")
        self.assertEqual(len(result.problems), 1)
        self.assertIn("instance-asr-1", result.problems[0])
        self.assertIn("generation 3", result.problems[0])
        self.assertIn("job-1", result.problems[0])
        self.assertIn(QUARANTINE_RELEASE_COMMAND, result.problems[0])
        self.assertEqual(result.facts["quarantined_slots"], 1)
        self.assertEqual(result.facts["quarantined_attempts"], 1)

    def test_no_quarantined_lease_is_clean(self) -> None:
        result = runtime_check.check_quarantine(
            _FakeCursor(), read_leases=lambda cursor: (), count_attempts=lambda cursor: 0
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.problems, ())
        self.assertEqual(result.facts["quarantined_slots"], 0)


UNSETTLED_ROW: dict[str, Any] = {
    "lease_id": "lease-9",
    "operation_id": "job-9",
    "attempt_id": "attempt-9",
    "stage_id": "asr",
    "reserved_slots": 2,
}


class UnsettledLeaseCheckTests(unittest.TestCase):
    def test_a_reserved_lease_past_its_deadline_is_named(self) -> None:
        result = runtime_check.check_unsettled_leases(
            _FakeCursor(),
            now_us=1_700_000_000_000_000,
            limit=8,
            read_candidates=lambda cursor, *, now_us, limit: (UNSETTLED_ROW,),
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("job-9", result.problems[0])
        self.assertIn("reserved 2 slot(s)", result.problems[0])
        self.assertEqual(result.facts["eligible"], 1)

    def test_no_eligible_lease_is_clean(self) -> None:
        result = runtime_check.check_unsettled_leases(
            _FakeCursor(),
            now_us=1_700_000_000_000_000,
            limit=8,
            read_candidates=lambda cursor, *, now_us, limit: (),
        )
        self.assertEqual(result.status, "ok")


class AbandonedJudgmentCheckTests(unittest.TestCase):
    def test_an_exhausted_row_with_its_instant_is_reported_as_facts(self) -> None:
        result = runtime_check.check_abandoned_judgments(
            _FakeCursor(),
            read_ledger=lambda cursor: (
                {"job_id": "job-1", "judged_at_us": 44000000},
                {"job_id": "job-2", "judged_at_us": 45000000},
            ),
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.facts["exhausted"], 2)
        self.assertEqual(result.facts["latest_judged_at_us"], 45000000)
        self.assertEqual(result.facts["missing_judged_at_us"], 0)

    def test_an_exhausted_row_without_its_instant_is_the_defect(self) -> None:
        result = runtime_check.check_abandoned_judgments(
            _FakeCursor(),
            read_ledger=lambda cursor: ({"job_id": "job-3", "judged_at_us": None},),
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("job-3", result.problems[0])
        self.assertIn("0073", result.problems[0])


class ImageParityCheckTests(unittest.TestCase):
    def test_both_faces_on_the_approved_tag_are_clean(self) -> None:
        facts = runtime_check.HostFacts.from_document(_healthy_host_facts())
        result = runtime_check.check_image_parity(facts, repo_root=ROOT)
        self.assertEqual(result.status, "ok", result.problems)

    def test_a_compute_face_on_another_tag_is_named(self) -> None:
        document = _healthy_host_facts()
        document["compute_env"] = (
            "PYTHON_IMAGE=speechnexus-python:old-tag-r1\n"
            "CONTROLLER_IMAGE=speechnexus-node-controller:72986f61\n"
        )
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("speechnexus-python:old-tag-r1", result.problems[0])
        self.assertIn("72986f61-r1", result.problems[0])

    def test_an_app_pod_on_another_tag_is_named(self) -> None:
        document = _healthy_host_facts()
        document["app_pods"]["items"][0]["spec"]["containers"][0]["image"] = (
            "speechnexus-python:stale-r1"
        )
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("api-abc", result.problems[0])
        self.assertIn("speechnexus-python:stale-r1", result.problems[0])

    def test_without_host_facts_the_check_says_so_instead_of_passing(self) -> None:
        result = runtime_check.check_image_parity(runtime_check.HostFacts(), repo_root=ROOT)
        self.assertEqual(result.status, "host_only")
        self.assertEqual(result.problems, ())


class GenerationAgreementCheckTests(unittest.TestCase):
    def test_a_drifted_generation_is_named_with_the_adoption_command(self) -> None:
        result = runtime_check.check_generation_agreement(
            (
                {
                    "instance_id": "instance-asr-1",
                    "instance_generation": 1,
                    "host_node_id": "megacube",
                    "current_generation": 11,
                    "generation_high_water": 11,
                },
            )
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("generation 1", result.problems[0])
        self.assertIn("generation 11", result.problems[0])
        from speechnexus_backend.controller_head import ADOPTION_COMMAND

        self.assertIn(ADOPTION_COMMAND, result.problems[0])

    def test_matching_generations_are_clean(self) -> None:
        result = runtime_check.check_generation_agreement(
            (
                {
                    "instance_id": "instance-asr-1",
                    "instance_generation": 11,
                    "host_node_id": "megacube",
                    "current_generation": 11,
                    "generation_high_water": 11,
                },
            )
        )
        self.assertEqual(result.status, "ok")


class LiveInventoryCheckTests(unittest.TestCase):
    def test_the_approved_digest_matching_the_runtime_is_clean(self) -> None:
        result = runtime_check.check_live_inventory(
            runtime_check.HostFacts.from_document(_healthy_host_facts()), repo_root=ROOT
        )
        self.assertEqual(result.status, "ok", result.problems)

    def test_a_runtime_reporting_another_digest_is_named(self) -> None:
        document = _healthy_host_facts()
        document["observations"] = {
            "speechnexus-python:72986f61-r1": {"containerd": "sha256:" + "b" * 64}
        }
        result = runtime_check.check_live_inventory(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("sha256:" + "b" * 64, result.problems[0])

    def test_without_observations_the_check_says_so_instead_of_passing(self) -> None:
        result = runtime_check.check_live_inventory(runtime_check.HostFacts(), repo_root=ROOT)
        self.assertEqual(result.status, "host_only")


class MainTests(unittest.TestCase):
    """End to end: one JSON line, the exit code a supervisor reads, no second verdict."""

    def _run(self, facts: dict[str, Any] | None, *extra: str) -> tuple[int, dict[str, Any]]:
        argv = ["--repo-root", str(ROOT), "--only", "image_parity,live_inventory", *extra]
        if facts is not None:
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
                json.dump(facts, handle)
            argv.extend(["--host-facts", handle.name])
        out = io.StringIO()
        code = runtime_check.main(argv, out=out)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, out.getvalue())
        return code, json.loads(lines[0])

    def test_a_healthy_platform_prints_one_line_with_no_problems(self) -> None:
        code, payload = self._run(_healthy_host_facts())
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["event"], "runtime_check")
        self.assertEqual(payload["problems"], [])
        statuses = {check["check"]: check["status"] for check in payload["checks"]}
        self.assertEqual(statuses, {"image_parity": "ok", "live_inventory": "ok"})

    def test_a_problem_makes_the_exit_non_zero_and_names_the_check(self) -> None:
        document = _healthy_host_facts()
        document["compute_containers"] = [
            {"Names": "gateway", "Image": "speechnexus-python:old-tag-r1"}
        ]
        code, payload = self._run(document)
        self.assertEqual(code, 1, payload)
        self.assertEqual(len(payload["problems"]), 1)
        self.assertTrue(payload["problems"][0].startswith("image_parity: "), payload)

    def test_without_host_facts_the_host_checks_report_host_only_and_exit_clean(self) -> None:
        code, payload = self._run(None)
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["problems"], [])
        self.assertEqual(
            [check["status"] for check in payload["checks"]], ["host_only", "host_only"]
        )

    def test_a_missing_identity_is_unavailable_not_a_platform_problem(self) -> None:
        out = io.StringIO()
        code = runtime_check.main(["--only", "quarantine"], out=out)
        self.assertEqual(code, runtime_check.EXIT_UNAVAILABLE)
        payload = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual(payload["problems"], [])
        self.assertEqual(payload["checks"][0]["status"], "unavailable")


if __name__ == "__main__":
    unittest.main()
