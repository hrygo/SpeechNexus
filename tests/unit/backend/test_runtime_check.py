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
import os
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

from speechnexus_backend.ops import runtime_check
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
                },
                {
                    "reference": "speechnexus-python:72986f61-r1",
                    "runtime": "docker",
                    "digest_kind": "docker_image_id",
                    "digest": "sha256:" + "c" * 64,
                },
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
        "observations": {
            "speechnexus-python:72986f61-r1": {
                "containerd": "sha256:" + "a" * 64,
                "docker": "sha256:" + "c" * 64,
            }
        },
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

    def test_a_finished_cronjob_pod_is_history_not_the_running_plane(self) -> None:
        document = _healthy_host_facts()
        finished = {
            "metadata": {"name": "engine-readiness-29933417-4jbxt"},
            "status": {"phase": "Succeeded"},
            "spec": {
                "containers": [
                    {"name": "engine-readiness", "image": "speechnexus-python:before-release-r1"}
                ]
            },
        }
        document["app_pods"]["items"].append(finished)
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        # Every release leaves the previous tag in CronJob history; judging those Pods
        # would report a parity problem for hours after a correct rollout.
        self.assertEqual(result.status, "ok", result.problems)

    def test_a_compute_container_on_another_tag_is_named(self) -> None:
        document = _healthy_host_facts()
        document["compute_containers"] = [
            {"Names": "speechnexus-cluster-compute-gateway-1", "Image": "speechnexus-python:old-r1"}
        ]
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("speechnexus-cluster-compute-gateway-1", result.problems[0])

    def test_named_release_pin_checks_deployment_and_owned_pod(self) -> None:
        document = _healthy_host_facts()
        image = "speechnexus-python:file-ref"
        pins = {"application": {"Deployment/api": {"api": image}}}
        document["versions_env"] += "WORKLOAD_IMAGE_PINS=" + json.dumps(pins) + "\n"
        pod = document["app_pods"]["items"][0]
        pod["metadata"]["ownerReferences"] = [{"uid": "rs", "controller": True}]
        pod["spec"]["containers"][0]["image"] = image
        deployment: dict[str, Any] = {
            "kind": "Deployment",
            "metadata": {"uid": "deployment", "name": "api"},
            "spec": {"template": {"spec": {"containers": [{"name": "api", "image": image}]}}},
        }
        replicaset = {
            "kind": "ReplicaSet",
            "metadata": {
                "uid": "rs",
                "name": "api-replicaset",
                "ownerReferences": [{"uid": "deployment", "controller": True}],
            },
            "spec": {},
        }
        document["app_workloads"] = {"items": [deployment, replicaset]}

        def check() -> runtime_check.CheckResult:
            return runtime_check.check_image_parity(
                runtime_check.HostFacts.from_document(document), repo_root=ROOT
            )

        self.assertEqual(check().status, "ok")
        pod["spec"]["containers"][0]["image"] = "speechnexus-python:72986f61-r1"
        self.assertIn("api-abc", " ".join(check().problems))
        pod["spec"]["containers"][0]["image"] = image
        deployment["spec"]["template"]["spec"]["containers"][0]["image"] = "other:wrong"
        self.assertIn("Deployment/api", " ".join(check().problems))
        document["app_workloads"] = {"items": [replicaset]}
        self.assertIn("declares None", " ".join(check().problems))

    def test_named_compute_pin_requires_the_actual_container(self) -> None:
        document = _healthy_host_facts()
        name = "speechnexus-cluster-compute-gateway-1"
        image = "speechnexus-python:gateway-ref"
        document["versions_env"] += (
            "WORKLOAD_IMAGE_PINS=" + json.dumps({"compute": {name: image}}) + "\n"
        )
        document["compute_containers"][0] = {"Names": name, "Image": image}
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "ok")
        document["compute_containers"][0]["Names"] = "unrelated-gateway"
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertIn(f"compute container {name!r} runs None", " ".join(result.problems))

    def test_named_compute_pin_requires_running_and_rendered_image(self) -> None:
        document = _healthy_host_facts()
        name = "speechnexus-cluster-compute-gateway-1"
        image = "speechnexus-python:approved-gateway"
        controller = "speechnexus-node-controller:72986f61"
        document["versions_env"] += (
            "WORKLOAD_IMAGE_PINS=" + json.dumps({"compute": {name: image}}) + "\n"
        )
        document["compute_env"] = f"PYTHON_IMAGE={image}\nCONTROLLER_IMAGE={controller}\n"
        document["compute_containers"][0] = {"Names": name, "Image": image}
        document["compute_compose_images"] = {name: image, "controller": controller}

        def check() -> runtime_check.CheckResult:
            return runtime_check.check_image_parity(
                runtime_check.HostFacts.from_document(document), repo_root=ROOT
            )

        self.assertEqual(check().status, "ok")
        document["compute_compose_images"][name] = "speechnexus-python:stale"
        self.assertIn("active Compose service", " ".join(check().problems))
        del document["compute_compose_images"][name]
        self.assertIn("cannot render", " ".join(check().problems))
        document["compute_compose_images"][name] = image
        document["compute_containers"][0]["Image"] = "speechnexus-python:stale"
        self.assertIn("runs 'speechnexus-python:stale'", " ".join(check().problems))

    def test_a_web_pod_on_a_tag_nothing_declared_is_named(self) -> None:
        document = _healthy_host_facts()
        document["versions_env"] += "WORKBENCH_WEB_IMAGE=speechnexus-workbench-web:4e8bb0d0\n"
        document["app_pods"]["items"].append(
            {
                "metadata": {"name": "workbench-5c4578cd64-4jl86"},
                "spec": {
                    "containers": [
                        {"name": "workbench", "image": "speechnexus-workbench-web:203d412b"}
                    ]
                },
            }
        )
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        # This is the incident: the Web images pointed at a tag nothing had built, and
        # parity only compared the Python image, so the plane sat broken while green.
        self.assertEqual(result.status, "problem")
        self.assertTrue(
            any(
                "workbench-5c4578cd64-4jl86" in problem
                and "speechnexus-workbench-web:203d412b" in problem
                and "speechnexus-workbench-web:4e8bb0d0" in problem
                for problem in result.problems
            ),
            result.problems,
        )

    def test_a_pod_that_cannot_pull_its_declared_image_is_named(self) -> None:
        document = _healthy_host_facts()
        document["app_pods"]["items"].append(
            {
                "metadata": {"name": "admin-69f4dd66f8-6tgf2"},
                "spec": {
                    "containers": [{"name": "admin", "image": "speechnexus-python:72986f61-r1"}]
                },
                "status": {
                    "phase": "Pending",
                    "containerStatuses": [
                        {
                            "name": "admin",
                            "state": {
                                "waiting": {
                                    "reason": "ImagePullBackOff",
                                    "message": "failed to resolve reference …403 Forbidden",
                                }
                            },
                        }
                    ],
                },
            }
        )
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertTrue(
            any(
                "admin-69f4dd66f8-6tgf2" in problem and "ImagePullBackOff" in problem
                for problem in result.problems
            ),
            result.problems,
        )

    def test_a_container_still_being_created_is_not_a_problem(self) -> None:
        document = _healthy_host_facts()
        document["app_pods"]["items"][0]["status"] = {
            "phase": "Pending",
            "containerStatuses": [
                {"name": "api", "state": {"waiting": {"reason": "ContainerCreating"}}}
            ],
        }
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        # A rollout must not look like an alarm for the seconds it spends creating
        # containers; only a reason that keeps the container from starting is one.
        self.assertEqual(result.status, "ok", result.problems)

    def test_a_declared_image_that_nothing_runs_is_named(self) -> None:
        document = _healthy_host_facts()
        document["versions_env"] += "GATEWAY_WEB_IMAGE=speechnexus-gateway-web:4e8bb0d0\n"
        result = runtime_check.check_image_parity(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        # The other direction of the same rule: a key that pins an image no unit runs is
        # a second authority drifting from the plane -- a typo reads as "declared, fine".
        self.assertEqual(result.status, "problem")
        self.assertTrue(
            any(
                "GATEWAY_WEB_IMAGE" in problem and "speechnexus-gateway-web:4e8bb0d0" in problem
                for problem in result.problems
            ),
            result.problems,
        )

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
        from speechnexus_backend.ops.controller_head import ADOPTION_COMMAND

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
        document["observations"]["speechnexus-python:72986f61-r1"]["containerd"] = (
            "sha256:" + "b" * 64
        )
        result = runtime_check.check_live_inventory(
            runtime_check.HostFacts.from_document(document), repo_root=ROOT
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("sha256:" + "b" * 64, result.problems[0])

    def test_without_observations_the_check_says_so_instead_of_passing(self) -> None:
        result = runtime_check.check_live_inventory(runtime_check.HostFacts(), repo_root=ROOT)
        self.assertEqual(result.status, "host_only")


class CaptureHostFactsTests(unittest.TestCase):
    """``--capture-host-facts`` reads the files the deployment actually has.

    The tag has one definition point: ``deploy/cluster/versions.env``. A capture that
    looked for it under ``.runtime/cluster`` recorded ``versions_env: null`` on every
    real host, so ``image_parity`` could never leave ``host_only``/``unavailable`` and
    the documented host command was decoration. The mutation below is the old path.
    """

    def _tree(self, directory: Path, *, versions_at: str) -> Path:
        (directory / ".runtime/cluster").mkdir(parents=True)
        (directory / "deploy/cluster/compute").mkdir(parents=True)
        (directory / "deploy/images").mkdir(parents=True)
        (directory / "deploy/cluster/compute/approved-templates.json").write_text(
            '{"templates": []}'
        )
        # No inventory: the capture then never asks kubectl anything, which keeps this
        # test about the file paths rather than about a reachable cluster.
        (directory / ".runtime/cluster/compose.env").write_text("COMPOSE=1\n")
        (directory / ".runtime/cluster/compute.env").write_text("COMPUTE=1\n")
        (directory / versions_at).mkdir(parents=True, exist_ok=True)
        (directory / versions_at / "versions.env").write_text("PYTHON_IMAGE=tag-r1\n")
        shutil.copy(
            ROOT / "deploy/images/verify-image-inventory.py",
            directory / "deploy/images/verify-image-inventory.py",
        )
        return directory

    def test_the_tag_is_read_from_the_single_definition_point(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._tree(Path(directory), versions_at="deploy/cluster")
            facts = runtime_check.capture_host_facts(root, expect_context="ctx")
        self.assertEqual(facts.versions_env, "PYTHON_IMAGE=tag-r1\n")
        self.assertEqual(facts.compute_env, "COMPUTE=1\n")

    def test_a_versions_file_only_under_runtime_is_not_a_capture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = self._tree(Path(directory), versions_at=".runtime/cluster")
            facts = runtime_check.capture_host_facts(root, expect_context="ctx")
        # The mutation: the old location must not satisfy the capture.
        self.assertIsNone(facts.versions_env)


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
            {"Names": "gateway", "Image": "speechnexus-python:old-tag-r1"},
            # The controller stays observed: this case injects exactly one defect (a
            # tag mismatch) and a second finding would hide which one the exit code means.
            {"Names": "controller", "Image": "speechnexus-node-controller:72986f61"},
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

    def test_an_identity_the_deployment_never_wires_is_a_coverage_gap_not_an_alarm(self) -> None:
        # The cluster does not configure the optional cancellation-debt reader. Calling
        # that "unavailable" made the CronJob exit 3 on every run -- a sentinel that is
        # red forever teaches people to ignore it, which is worse than saying "not wired".
        out = io.StringIO()
        code = runtime_check.main(["--only", "abandoned_judgments"], out=out)
        self.assertEqual(code, runtime_check.EXIT_CLEAN)
        payload = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual(payload["problems"], [])
        self.assertEqual(payload["checks"][0]["status"], "not_configured")
        self.assertIn("does not set", payload["checks"][0]["facts"]["reason"])

    def test_a_wired_identity_that_cannot_be_read_is_still_unavailable(self) -> None:
        # The other half of the distinction: a DSN that is present but unusable is an
        # outage, and the Job must fail so someone looks.
        out = io.StringIO()
        code = runtime_check.main(
            ["--only", "quarantine", "--database-url", "postgresql://nobody@127.0.0.1:1/x"],
            out=out,
        )
        self.assertEqual(code, runtime_check.EXIT_UNAVAILABLE)
        payload = json.loads(out.getvalue().splitlines()[0])
        self.assertEqual(payload["problems"], [])
        self.assertEqual(payload["checks"][0]["status"], "unavailable")


class EngineReachabilityTests(unittest.TestCase):
    """The engine hop is a fact this process observes, and losing it must be red.

    Three states, and the difference between them is the whole point: a reachable
    engine is ``ok``, an engine that refuses or times out is ``problem`` (someone
    looks), and a deployment that stopped passing the URL is ``unavailable`` (the
    wiring is gone -- a red sentinel, never a silent pass).
    """

    def test_a_reachable_engine_is_ok_and_names_its_latency(self) -> None:
        result = runtime_check.check_engine_reachability(
            "http://engine-asr-1:18190/health", opener=lambda _url, _timeout: 200
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.problems, ())
        self.assertEqual(result.facts["status_code"], 200)
        self.assertIn("elapsed_ms", result.facts)

    def test_an_unreachable_engine_is_a_problem_naming_the_url(self) -> None:
        def refuse(_url: str, _timeout: float) -> int:
            raise OSError("connection refused")

        result = runtime_check.check_engine_reachability(
            "http://engine-asr-1:18190/health", opener=refuse
        )
        self.assertEqual(result.status, "problem")
        self.assertEqual(len(result.problems), 1)
        self.assertIn("http://engine-asr-1:18190/health", result.problems[0])
        self.assertIn("OSError", result.problems[0])
        self.assertEqual(result.facts["error"], "OSError")

    def test_a_non_200_answer_is_a_problem_not_a_slow_ok(self) -> None:
        result = runtime_check.check_engine_reachability(
            "http://engine-asr-1:18190/health", opener=lambda _url, _timeout: 503
        )
        self.assertEqual(result.status, "problem")
        self.assertIn("HTTP 503", result.problems[0])

    def test_a_deployment_that_stops_passing_the_url_is_red_not_green(self) -> None:
        # The wiring mutation: delete SPEECHNEXUS_ENGINE_HEALTH_URL and the check must
        # stop claiming anything. ``unavailable`` makes the Job exit 3.
        result = runtime_check.check_engine_reachability("")
        self.assertEqual(result.status, "unavailable")
        self.assertEqual(result.problems, ())
        self.assertIn(runtime_check.ENGINE_HEALTH_VARIABLE, result.facts["reason"])

    def test_the_checker_reads_the_environment_url_and_fails_the_job(self) -> None:
        with unittest.mock.patch.dict(
            os.environ,
            {runtime_check.ENGINE_HEALTH_VARIABLE: "http://127.0.0.1:1/health"},
            clear=False,
        ):
            out = io.StringIO()
            code = runtime_check.main(
                ["--only", "engine_reachability", "--engine-timeout-seconds", "1"], out=out
            )
        self.assertEqual(code, runtime_check.EXIT_PROBLEMS)
        payload = json.loads(out.getvalue().splitlines()[0])
        self.assertTrue(payload["problems"], payload)
        self.assertEqual(payload["checks"][0]["check"], "engine_reachability")

    def test_the_environment_name_is_the_one_the_renderer_sets(self) -> None:
        renderer = _render_config()
        readiness = {
            "SPEECHNEXUS_DATABASE_URL": "postgresql://sn_readiness@postgres:5432/x",
            "SPEECHNEXUS_ENGINE_HEALTH_URL": "http://engine-asr-1:18190/health",
        }
        api = {"SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL": "postgresql://rel@postgres/x"}
        values = renderer.runtime_check_env(api, readiness, {})
        self.assertEqual(
            values[runtime_check.ENGINE_HEALTH_VARIABLE], readiness["SPEECHNEXUS_ENGINE_HEALTH_URL"]
        )


def _render_config() -> Any:
    import importlib.util

    path = ROOT / "deploy/cluster/app-plane/render-config.py"
    spec = importlib.util.spec_from_file_location("render_config_for_engine_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == "__main__":
    unittest.main()
