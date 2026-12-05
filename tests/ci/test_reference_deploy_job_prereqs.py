"""Guard the reference deployment's asynchronous Job prerequisites against drift.

`deploy/compose.yaml` can render and start while the deployment still cannot run a
single asynchronous Job: the image build may not include every workspace member,
`minio-init` may stop creating the bucket the gateway writes staging results to,
or the dispatcher container may start the worker before anything checks the
post-claim grants, the migration head or the two Job buckets.

This module parses text only, like the other ``tests/ci`` guards. It runs under
the system interpreter and never imports the backend, builds an image, connects
to PostgreSQL or starts a container. Mutations that must turn it red:

- removing the execution-result bucket from ``deploy/init-object-storage.py``;
- removing the result-bucket probe from ``deploy/job-startup-gate.py`` or
  unwiring the gate from the dispatcher entrypoint;
- dropping a grant group for one role from the provisioning path (the call is
  matched per role, so a group that survives only on another role is red) or
  from its documentation;
- dropping a workspace member's source ``COPY`` line (the guard requires the
  metadata and the source line, not just one occurrence of the member name);
- letting ``deploy/README.md`` describe an older gate: a post-claim relation
  removed from its list, a stale relation or column count, the removed
  ``pending`` migration-head wording, or a lane the bootstrap does not assemble
  presented as selectable. The guard reads the gate's own write surface and
  ``GATEWAY_CONFIGS`` and compares them with that description.
- naming a bucket in a private gateway example that the deployment does not use:
  every lane example's ``objects.input_bucket`` must equal the
  ``SPEECHNEXUS_OBJECT_STORAGE_BUCKET`` value in ``deploy/compose.env.example``
  and its ``objects.result_bucket`` the ``SPEECHNEXUS_EXECUTION_RESULT_BUCKET``
  one. A wrong ``input_bucket`` does not fail startup; the gateway rejects the
  first Job's input with ``execution_input_scope_mismatch`` before it calls the
  engine, so the Job is quarantined instead of running.

The behaviour that cannot be proven from text - every check runs, a failure
exits 1, a failure never ``exec``s and a clean run does - is proven by
``tests/unit/test_job_startup_gate.py``, which calls ``main()`` with injected
collaborators. The text guard here only requires that the wiring it can see still
exists and that the exit happens after the failure branch.
"""

from __future__ import annotations

import ast
import json
import re
import unittest
from pathlib import Path

from tests.ci.interpreter_floor import source_tree

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy/compose.yaml"
ENV_EXAMPLE = ROOT / "deploy/compose.env.example"
PRIVATE_EXAMPLES = ROOT / "deploy/private"
INIT_STORAGE = ROOT / "deploy/init-object-storage.py"
MANUAL = ROOT / "docs/operations/compose-minimal.md"
PYTHON_IMAGE = ROOT / "deploy/images/python.Dockerfile"
GATE = ROOT / "deploy/job-startup-gate.py"
PROVISION = ROOT / "scripts/dev-env/provision-job-roles.py"
MINIMAL_DOC = ROOT / "docs/operations/compose-minimal.md"
RUNBOOK = ROOT / "docs/operations/async-job-runbook.md"
DEPLOY_README = ROOT / "deploy/README.md"
PREFLIGHT = ROOT / "scripts/dev-env/check-async-job-prereqs.py"
PROJECT = ROOT / "pyproject.toml"

DISPATCH_GRANT_GROUPS = (
    "job_runtime_grants",
    "job_dispatch_grants",
    "public_job_grants",
    "cancellation_reconciliation_grants",
    "coordination_runtime_grants",
)
JOB_DSNS = (
    "SPEECHNEXUS_JOB_WRITER_DATABASE_URL",
    "SPEECHNEXUS_JOB_ADMISSION_DATABASE_URL",
    "SPEECHNEXUS_JOB_DISPATCH_DATABASE_URL",
)
ARTIFACT = "ARTIFACT_BUCKET_ENV"
RESULT = "RESULT_BUCKET_ENV"
WORKSPACE_MEMBER = re.compile(r"^members\s*=\s*\[(?P<members>[^\]]*)\]", re.MULTILINE)
SERVICE_HEADER = re.compile(r"(?m)^  (?P<name>[a-z][a-z0-9-]*):\n")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def service_block(document: str, name: str) -> str:
    """Return one Compose service block without its siblings."""
    header = re.search(rf"(?m)^  {re.escape(name)}:\n", document)
    if header is None:
        return ""
    following = SERVICE_HEADER.search(document, header.end())
    end = following.start() if following is not None else len(document)
    return document[header.start() : end]


def normalise(document: str) -> str:
    """Collapse wrapping so a claim is matched across source line breaks."""
    return re.sub(r"\s+", " ", document)


GATE_START = "the gate verifies the prerequisites the worker"
GATE_END = "The startup check runs before the dispatcher exists"


def deploy_readme_gate_description() -> str:
    """Return only the paragraphs that describe what the gate checks.

    The rest of the file mentions the same relations, buckets and lanes for other
    roles, so a whole-document ``assertIn`` would stay green after this part lost
    a fact. The two anchors fail loudly if the document is restructured instead of
    silently matching nothing.
    """
    document = read(DEPLOY_README)
    start = document.index(GATE_START)
    end = document.index(GATE_END, start)
    return document[start:end]


def literal_assignment(path: Path, name: str) -> object:
    """Return one module-level literal assignment without importing the module.

    ``deploy/`` and ``scripts/dev-env/`` read backend constants at runtime, which
    the dependency-free interpreter running this suite cannot import; the literal
    copies they must agree on are still checkable as syntax.
    """
    for node in source_tree(path).body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target, value = node.target.id, node.value
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            target, value = node.targets[0].id, node.value
        else:
            continue
        if target == name and value is not None:
            return ast.literal_eval(value)
    raise AssertionError(f"{name} is not a literal assignment in {path}")


def workspace_members() -> list[str]:
    match = WORKSPACE_MEMBER.search(read(PROJECT))
    if match is None:
        raise AssertionError("pyproject.toml declares no uv workspace members")
    return re.findall(r'"([^"]+)"', match.group("members"))


class ReferenceDeployBuildTests(unittest.TestCase):
    def test_the_python_image_copies_every_uv_workspace_member(self) -> None:
        # The image runs `uv sync --all-packages`, which resolves every workspace
        # member. A member whose metadata is missing fails the build; a member whose
        # src is missing still builds (an empty wheel) and then fails at import, so
        # both COPY lines are required, not just one occurrence of the name.
        dockerfile = read(PYTHON_IMAGE)
        missing = []
        for member in workspace_members():
            metadata = re.search(
                rf"(?m)^COPY [^\n]*\b{re.escape(member)}/(pyproject\.toml|README\.md)\b",
                dockerfile,
            )
            sources = re.search(
                rf"(?m)^COPY [^\n]*\b{re.escape(member)}/src\b",
                dockerfile,
            )
            if metadata is None:
                missing.append(f"{member}: metadata COPY")
            if sources is None:
                missing.append(f"{member}: src COPY")
        self.assertEqual(
            missing,
            [],
            "deploy/images/python.Dockerfile must COPY every uv workspace member's "
            f"metadata and src: {missing}",
        )


class ObjectStorageInitTests(unittest.TestCase):
    def bucket_block(self) -> str:
        source = read(INIT_STORAGE)
        match = re.search(r"(?ms)^    buckets = \{(?P<body>.*?)^    \}", source)
        self.assertIsNotNone(match, "init-object-storage.py declares no buckets mapping")
        assert match is not None
        return match.group("body")

    def test_the_execution_result_bucket_is_created_and_versioned(self) -> None:
        # The gateway writes staging results into the private configs'
        # `objects.result_bucket`; the dispatcher reads them back from
        # SPEECHNEXUS_EXECUTION_RESULT_BUCKET. Without this entry the bucket is
        # missing and the first publication fails after a Job was claimed.
        block = self.bucket_block()
        self.assertIn("SPEECHNEXUS_EXECUTION_RESULT_BUCKET", block)
        self.assertIn("SPEECHNEXUS_OBJECT_STORAGE_BUCKET", block)
        self.assertIn("SPEECHNEXUS_TRANSCRIPTION_INPUT_BUCKET", block)
        source = read(INIT_STORAGE)
        self.assertIn("set_bucket_versioning(bucket, VersioningConfig(ENABLED))", source)
        self.assertIn("bucket ready: {bucket} (versioning enabled)", source)

    def test_minio_init_receives_the_same_result_bucket_variable(self) -> None:
        block = service_block(read(COMPOSE), "minio-init")
        self.assertIn(
            "SPEECHNEXUS_EXECUTION_RESULT_BUCKET: "
            "${SPEECHNEXUS_EXECUTION_RESULT_BUCKET:-speechnexus-results}",
            block,
        )


class GatewayExampleBucketAgreementTests(unittest.TestCase):
    """Every lane example must read and write the buckets the deployment sets.

    A lane example that names its own bucket teaches a deployment the gateway
    accepts and the API contradicts. The one that cost a full window is
    `objects.input_bucket`: the Job command carries the asset's
    `storage.storage_bucket` taken from `SPEECHNEXUS_OBJECT_STORAGE_BUCKET`
    (``public_job_admission.py:466``), and the gateway refuses any other bucket
    with ``execution_input_scope_mismatch`` (``execution_objects_minio.py:110``)
    *before* it calls the engine, so the first Job is quarantined instead of
    running. `objects.result_bucket` has the same shape against
    ``SPEECHNEXUS_EXECUTION_RESULT_BUCKET``. Both sides are read here rather than
    restated, so moving a bucket in the environment example keeps this green and
    only a drifting lane example turns it red.
    """

    def env_example_value(self, key: str) -> str:
        for line in read(ENV_EXAMPLE).splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            name, _, value = stripped.partition("=")
            if name.strip() == key:
                return value.strip()
        raise AssertionError(f"deploy/compose.env.example 没有生效的 {key}")

    def buckets_of(self, path: Path) -> dict[str, str] | None:
        """The bucket leaves of one example, or None when it declares no objects."""
        objects = json.loads(read(path)).get("objects")
        if not isinstance(objects, dict):
            return None
        return {key: value for key, value in objects.items() if key.endswith("bucket")}

    def test_every_lane_example_reads_the_bucket_the_api_writes_assets_to(self) -> None:
        artifact = self.env_example_value("SPEECHNEXUS_OBJECT_STORAGE_BUCKET")
        declared = []
        for path in sorted(PRIVATE_EXAMPLES.glob("gateway-*.example.json")):
            buckets = self.buckets_of(path)
            if buckets is None or "input_bucket" not in buckets:
                continue
            declared.append(path.name)
            self.assertEqual(
                buckets["input_bucket"],
                artifact,
                f"{path.name} 的 objects.input_bucket 必须等于 "
                f"SPEECHNEXUS_OBJECT_STORAGE_BUCKET={artifact}：Job 命令里的资产桶取自该键"
                "（/v1/nexus/assets 与 admission 写入的是同一个桶），不一致时首个 Job 在调用"
                "引擎前被判 execution_input_scope_mismatch 并隔离",
            )
        self.assertEqual(
            sorted(declared),
            ["gateway-file-asr.example.json", "gateway-file-voice-clone.example.json"],
            "读取 Job 输入资产的两条 lane（file_asr_v1、file_voice_clone_v1）都必须声明 "
            "objects.input_bucket；新增一条读取输入资产的 lane 时把它补进这个清单",
        )

    def test_every_lane_example_stages_results_in_the_execution_result_bucket(self) -> None:
        result = self.env_example_value("SPEECHNEXUS_EXECUTION_RESULT_BUCKET")
        checked = []
        for path in sorted(PRIVATE_EXAMPLES.glob("gateway-*.example.json")):
            buckets = self.buckets_of(path)
            if buckets is None:
                continue
            checked.append(path.name)
            self.assertEqual(
                buckets.get("result_bucket"),
                result,
                f"{path.name} 的 objects.result_bucket 必须等于 "
                f"SPEECHNEXUS_EXECUTION_RESULT_BUCKET={result}：worker 按该键读回 staging 结果",
            )
        self.assertTrue(checked, "deploy/private 下应当至少有一份 gateway lane 示例")


class DispatcherStartupGateTests(unittest.TestCase):
    def test_the_dispatcher_entrypoint_is_the_gate_not_the_worker(self) -> None:
        worker = service_block(read(COMPOSE), "job-dispatch-worker")
        self.assertIn('entrypoint: ["python", "/opt/speechnexus/job-startup-gate.py"]', worker)
        self.assertIn('command: ["speechnexus-job-dispatch-worker"]', worker)
        self.assertIn("./job-startup-gate.py:/opt/speechnexus/job-startup-gate.py:ro", worker)
        self.assertIn(
            "${SPEECHNEXUS_PRIVATE_CONFIG_DIR:?set SPEECHNEXUS_PRIVATE_CONFIG_DIR in compose.env}"
            ":/run/speechnexus-private:ro",
            worker,
        )
        self.assertIn("SPEECHNEXUS_JOB_GATE_PRIVATE_DIR: /run/speechnexus-private", worker)

    def test_the_gate_probes_both_job_buckets_before_the_worker_runs(self) -> None:
        # Deleting the result-bucket probe must turn this test red: that probe is
        # what makes a missing/unversioned execution bucket fail before a claim
        # instead of at the first result publication.
        gate = read(GATE)
        self.assertIn('RESULT_BUCKET_ENV = "SPEECHNEXUS_EXECUTION_RESULT_BUCKET"', gate)
        self.assertIn('ARTIFACT_BUCKET_ENV = "SPEECHNEXUS_OBJECT_STORAGE_BUCKET"', gate)
        references = re.search(r"(?ms)def referenced_buckets\(.*?return \(", gate)
        self.assertIsNotNone(references, "the gate must collect the referenced buckets")
        assert references is not None
        self.assertIn(ARTIFACT, references.group(0))
        self.assertIn(RESULT, references.group(0))
        self.assertIn("client.bucket_exists(bucket.name)", gate)
        self.assertIn("client.get_bucket_versioning(bucket.name)", gate)
        self.assertIn("versioning.status != ENABLED", gate)

    def test_the_gate_execs_only_after_the_failure_branch(self) -> None:
        # The exact ordering is proven behaviourally by
        # tests/unit/test_job_startup_gate.py; a text guard can at least prove the
        # exec is delegated to the injected callable and sits after `if failures:`.
        gate = read(GATE)
        self.assertIn("execute: Callable[[str, Sequence[str]], Any]", gate)
        self.assertIn("execute(command[0], command)", gate)
        self.assertNotIn("os.execvp(command[0], command)", gate)
        failure_branch = gate.index("if failures:")
        exec_call = gate.index("execute(command[0], command)")
        self.assertLess(failure_branch, exec_call)
        self.assertIn("return 1", gate[failure_branch:exec_call])

    def test_the_gate_rejects_a_lane_the_bootstrap_does_not_assemble(self) -> None:
        # A kind inside the dispatchable union but outside the assembled lanes used
        # to be a `pending` line; the worker then claimed it and failed after claim.
        gate = read(GATE)
        self.assertIn("def gateway_lane_findings(", gate)
        self.assertIn("DISPATCHABLE_JOB_KIND_UNION", gate)
        self.assertIn("assembles no gateway lane", gate)
        self.assertNotIn("is not assembled by this bootstrap; its result_bucket", gate)
        self.assertIn("GATEWAY_CONFIGS", gate)
        self.assertIn('"asr": "gateway-file-asr.json"', gate)
        self.assertIn('"tts": "gateway-file-tts.json"', gate)
        # #1075: the two voice lanes are assembled under the same naming rule.
        self.assertIn('"voice_design": "gateway-file-voice-design.json"', gate)
        self.assertIn('"voice_clone": "gateway-file-voice-clone.json"', gate)
        # The resident-variant rule is the domain function the self-check also
        # calls; the gate must not grow a second spelling of it (#1075).
        self.assertIn(
            "from speechnexus_backend.speech.domain.lane_selection import "
            "resident_tts_variant_findings",
            gate,
        )
        self.assertIn("resident_tts_variant_findings(kinds, kinds_env=KINDS_ENV)", gate)

    def test_the_gate_covers_the_post_claim_write_columns(self) -> None:
        # Every relation the dispatcher writes after a claim must be named: the Job
        # transition, the result Artifact publication and the capacity release.
        gate = read(GATE)
        self.assertIn("has_column_privilege", gate)
        for table in (
            "speech_jobs",
            "coordination_jobs",
            "speech_job_events",
            "speech_job_cancellation_not_submitted",
            "speech_artifacts",
            "admission_leases",
            "admission_attempts",
            "workspace_quotas",
            "host_nodes",
            "engine_instances",
        ):
            self.assertIn(f'"{table}"', gate)
        self.assertIn("ARTIFACT_INSERT_COLUMNS", gate)
        self.assertIn("RELEASE_WRITE_TABLES", gate)
        self.assertIn("DISPATCH_STARTUP_PROBES", gate)
        self.assertIn("DISPATCH_VOICE_VALIDATION_PROBES", gate)
        self.assertIn("DISPATCH_ROLE_GUARD_SQL", gate)

    def test_the_gate_fails_closed_on_an_unreadable_migration_head(self) -> None:
        gate = read(GATE)
        self.assertIn("upgrade prerequisite", gate)
        self.assertIn("GRANT SELECT ON {table} TO {target}", gate)
        self.assertNotIn("migration head not verifiable", gate)

    def test_the_gate_names_the_external_engine_and_api_dsns_instead_of_failing(self) -> None:
        gate = read(GATE)
        self.assertIn("real engine and a registered ready instance are a deployment", gate)
        self.assertIn("503 job_unavailable", gate)
        self.assertIn("pending:", gate)

    def test_the_gate_reports_the_migration_profile(self) -> None:
        gate = read(GATE)
        self.assertIn("alembic_version", gate)
        self.assertIn("--profile migration run --rm migrate", gate)


class DeployReadmeGateTests(unittest.TestCase):
    """`deploy/README.md` must describe the gate that actually ships.

    The gate remains the single source of the write surface, the migration-head
    refusal and the assembled lanes; the README restates them for operators, so a
    change to any of the three turns this guard red until the README says the same
    thing. `tests/unit/test_job_startup_gate.py` proves the behaviour; this suite
    only proves the operator-facing description did not drift.
    """

    def test_the_readme_documents_every_post_claim_write_relation(self) -> None:
        surface = literal_assignment(PREFLIGHT, "DISPATCH_WRITE_PROBES")
        assert isinstance(surface, tuple)
        readme = normalise(deploy_readme_gate_description())
        for table, _, columns in surface:
            self.assertIn(f"`{table}`", readme, f"{table} must be documented")
            self.assertIsInstance(columns, tuple)
        self.assertIn(f"{len(surface)} relations", readme)
        self.assertIn(f"{sum(len(columns) for _, _, columns in surface)} columns", readme)

    def test_the_readme_states_the_migration_head_refusal(self) -> None:
        readme = normalise(deploy_readme_gate_description())
        self.assertIn("GRANT SELECT ON speech.alembic_version", readme)
        self.assertIn("refuses to start", readme)
        # The old wording made an unreadable head look like a supported upgrade.
        self.assertNotIn("reports the head as `pending`", readme)
        self.assertNotIn("instead of failing the upgrade", readme)

    def test_the_readme_documents_only_the_assembled_lanes(self) -> None:
        configs = literal_assignment(GATE, "GATEWAY_CONFIGS")
        assert isinstance(configs, dict)
        readme = normalise(deploy_readme_gate_description())
        for lane in configs:
            self.assertIn(f"`{lane}`", readme)
        self.assertIn("rejected at container", readme)
        self.assertIn("before a claim", readme)
        # Grant-only framing used to present the lane as a supported opt-in.
        self.assertNotIn("Enabling `voice_validation` is not only a kinds change", readme)
        self.assertNotIn("`voice_validation_worker_grants` relations are readable", readme)

    def test_the_manual_separates_the_kinds_rule_from_the_environment_rule(self) -> None:
        manual = normalise(MANUAL.read_text(encoding="utf-8"))
        self.assertIn("闸门", manual)
        self.assertIn("网关", manual)
        self.assertIn("网关的 `validate_request` 对未服务的 stage 抛", manual)
        self.assertIn("FileStageUnavailableError", manual)
        self.assertIn("INVALID_EXECUTION_REQUEST", manual)

    def test_the_readme_separates_the_kinds_rule_from_the_environment_rule(self) -> None:
        # #1075: "two variants" is two different failures. `kinds` naming two is
        # refused by the gate before a claim; `compose.env` configuring two is
        # refused by the gateway at startup. Conflating them hid the case that
        # actually escapes the gate, which the README must also name.
        readme = normalise(deploy_readme_gate_description())
        self.assertIn("That is a rule about `kinds`", readme)
        self.assertIn("the gateway itself refuses to start", readme)
        self.assertIn("disagrees with the", readme)
        self.assertIn("FileStageUnavailableError", readme)
        self.assertIn("INVALID_EXECUTION_REQUEST", readme)


class JobRoleProvisioningTests(unittest.TestCase):
    def statements_body(self) -> str:
        source = read(PROVISION)
        match = re.search(r"(?ms)^def statements\(.*?(?=^def |\Z)", source)
        self.assertIsNotNone(match, "provisioning script declares no statements()")
        assert match is not None
        return match.group(0)

    def test_each_role_installs_its_own_grant_groups(self) -> None:
        # Matching the role argument (not just the group name) is what makes a
        # group that survives only on another role red: the gate checks the
        # dispatch role, so a dispatch call removed is a real regression.
        body = self.statements_body()
        required = {
            "writer": (
                "job_runtime_grants",
                "job_dispatch_grants",
                "public_job_grants",
                "voice_draft_grants",
                "public_job_submission_grants",
                "job_cancellation_fence_grants",
                "cancellation_not_submitted_grants",
                "cancellation_reconciliation_grants",
                "deletion_plan_grants",
                "deletion_execution_grants",
                "realtime_tts_deletion_grants",
            ),
            "dispatch": (
                "job_runtime_grants",
                "job_dispatch_grants",
                "public_job_grants",
                "cancellation_reconciliation_grants",
            ),
            "admission": ("public_job_admission_grants",),
        }
        missing = []
        for role, groups in required.items():
            for group in groups:
                if re.search(rf"{group}\(\s*schema,\s*{role}\s*\)", body) is None:
                    missing.append(f"{group} for {role}")
        if (
            re.search(r"coordination_runtime_grants\(\s*schema,\s*speech_role=dispatch", body)
            is None
        ):
            missing.append("coordination_runtime_grants for dispatch")
        self.assertEqual(missing, [], f"provisioning script omits role grants: {missing}")
        source = read(PROVISION)
        for name in DISPATCH_GRANT_GROUPS:
            self.assertIn(f"{name}(", source)
        self.assertIn("voice_validation_worker_grants", source)
        self.assertIn('if "voice_validation" in kinds:', source)
        self.assertIn("public_job_admission_grants", source)
        self.assertIn("WRITER_BASELINE_SELECT", source)
        self.assertIn("if len({writer, admission, dispatch}) != 3", source)

    def test_both_documents_point_at_the_single_provisioning_script(self) -> None:
        for document in (MINIMAL_DOC, RUNBOOK):
            self.assertIn("scripts/dev-env/provision-job-roles.py", read(document))

    def test_the_minimal_runbook_documents_the_three_job_roles(self) -> None:
        document = read(MINIMAL_DOC)
        for role in ("sn_job_writer", "sn_job_admission", "sn_job_dispatch"):
            self.assertIn(f"`{role}`", document)
        for grant in DISPATCH_GRANT_GROUPS:
            self.assertIn(grant, document)
        self.assertIn("voice_validation_worker_grants", document)
        for password in (
            "SPEECHNEXUS_JOB_WRITER_ROLE_PASSWORD",
            "SPEECHNEXUS_JOB_ADMISSION_ROLE_PASSWORD",
            "SPEECHNEXUS_JOB_DISPATCH_ROLE_PASSWORD",
        ):
            self.assertIn(f"export {password}=", document)

    def test_the_documents_keep_the_engine_as_a_deployment_input(self) -> None:
        runbook = read(RUNBOOK)
        self.assertIn("真实引擎与已注册 `ready` 实例", runbook)
        self.assertIn("真实引擎", read(MINIMAL_DOC))


class JobDsnsStayOptionalTests(unittest.TestCase):
    def test_the_three_job_dsns_stay_blank_in_the_example_environment(self) -> None:
        # Prefilling any of them with a placeholder makes the base api service
        # refuse to start before the roles exist, so the opt-in must stay opt-in.
        lines = read(ENV_EXAMPLE).splitlines()
        for key in JOB_DSNS:
            self.assertIn(f"{key}=", lines, f"{key} must be declared")
        self.assertIn("SPEECHNEXUS_JOB_WRITER_ROLE_PASSWORD=change-me-job-writer-role", lines)

    def test_the_compose_api_service_forwards_the_job_writer_and_admission_dsns(self) -> None:
        api = service_block(read(COMPOSE), "api")
        for key in JOB_DSNS[:2]:
            self.assertIn(f"{key}: ${{{key}:-}}", api)


if __name__ == "__main__":
    unittest.main()
