#!/usr/bin/env python3
"""Static multi-target Dockerfile and dependency-isolation guard for WS-2 S3.3b.

Verifies without running a Docker daemon or installing project dependencies:
1. ``deploy/images/python.Dockerfile`` defines all four runtime stages
   (``runtime-control``, ``runtime-workbench-media``, ``runtime-gateway``, and
   final default stage ``all-in-one``), each running as ``USER 10001:10001``
   and copying ``/app/.venv`` from its dedicated builder stage.
2. Every local ``COPY`` source path in ``deploy/images/python.Dockerfile``
   exists in the repository checkout and is not masked by ``.dockerignore``.
3. Every uv workspace member declared in root ``pyproject.toml`` has both
   metadata and ``src`` ``COPY`` lines in ``workspace-base``.
4. ``backend/pyproject.toml`` isolates ``av`` under
   ``[project.optional-dependencies].media`` (never in core ``dependencies``)
   and retains ``alembic`` under ``[project.optional-dependencies].migrations``.
5. ``builder-control`` installs ``--package speechnexus-backend --extra migrations``
   and strictly excludes ``--extra media``, ``--all-extras``, ``--all-packages``,
   ``speechnexus-media``, ``speechnexus-asset-inspector``, and ``cpu-vad``.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

EXPECTED_RUNTIME_TARGETS: tuple[tuple[str, str], ...] = (
    ("runtime-control", "builder-control"),
    ("runtime-workbench-media", "builder-workbench-media"),
    ("runtime-gateway", "builder-gateway"),
    ("all-in-one", "builder-all-in-one"),
)

_FROM_RE = re.compile(r"(?i)^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+([A-Za-z0-9_.-]+))?\s*$")


@dataclass(frozen=True)
class DockerStage:
    base: str
    name: str | None
    instructions: tuple[str, ...]


def _logical_instructions(dockerfile_text: str) -> list[str]:
    """Join backslash-continued Dockerfile lines while stripping comments."""
    instructions: list[str] = []
    buffer: list[str] = []
    for raw_line in dockerfile_text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            if buffer:
                instructions.append(" ".join(buffer))
                buffer = []
            continue
        if stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            part = stripped[:-1].strip()
            if part:
                buffer.append(part)
        else:
            buffer.append(stripped)
            instructions.append(" ".join(buffer))
            buffer = []
    if buffer:
        instructions.append(" ".join(buffer))
    return instructions


def parse_stages(dockerfile_text: str) -> list[DockerStage]:
    stages: list[DockerStage] = []
    current_base: str | None = None
    current_name: str | None = None
    current_instructions: list[str] = []

    for inst in _logical_instructions(dockerfile_text):
        match = _FROM_RE.match(inst)
        if match is not None:
            if current_base is not None:
                stages.append(
                    DockerStage(
                        base=current_base,
                        name=current_name,
                        instructions=tuple(current_instructions),
                    )
                )
            current_base = match.group(1)
            current_name = match.group(2)
            current_instructions = []
        else:
            if current_base is not None:
                current_instructions.append(inst)

    if current_base is not None:
        stages.append(
            DockerStage(
                base=current_base,
                name=current_name,
                instructions=tuple(current_instructions),
            )
        )
    return stages


def _load_dockerignore_patterns(repo_root: Path) -> list[tuple[bool, str]]:
    ignore_path = repo_root / ".dockerignore"
    if not ignore_path.is_file():
        return []
    patterns: list[tuple[bool, str]] = []
    for raw in ignore_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pat = line[1:].strip().strip("/") if negated else line.strip("/")
        if pat:
            patterns.append((negated, pat))
    return patterns


def _is_dockerignored(rel_path: str, patterns: list[tuple[bool, str]]) -> bool:
    norm = rel_path.strip("/")
    if not norm or norm == ".":
        return False
    ignored = False
    parts = norm.split("/")
    prefixes = ["/".join(parts[: idx + 1]) for idx in range(len(parts))]
    for negated, pat in patterns:
        matched = any(
            fnmatch.fnmatchcase(candidate, pat) or fnmatch.fnmatchcase(Path(candidate).name, pat)
            for candidate in prefixes
        )
        if matched:
            ignored = not negated
    return ignored


def _parse_copy_sources(instruction: str) -> tuple[bool, list[str]]:
    """Return ``(has_from_flag, source_paths)`` for one ``COPY`` instruction."""
    tokens = instruction.split()
    if not tokens or tokens[0].upper() != "COPY":
        return False, []
    has_from = False
    args: list[str] = []
    for tok in tokens[1:]:
        if tok.startswith("--"):
            if tok.lower().startswith("--from="):
                has_from = True
            continue
        args.append(tok)
    if len(args) < 2:
        return has_from, []
    return has_from, args[:-1]


def _normalize_dep_name(spec: str) -> str:
    head = re.split(r"[<>=!~;\[\s]", spec.strip(), maxsplit=1)[0]
    return head.strip().lower().replace("_", "-")


def validate_repository(
    repo_root: Path,
    *,
    dockerfile_rel: str = "deploy/images/python.Dockerfile",
) -> list[str]:
    problems: list[str] = []
    dockerfile_path = repo_root / dockerfile_rel
    root_pyproject_path = repo_root / "pyproject.toml"
    backend_pyproject_path = repo_root / "backend/pyproject.toml"

    for required in (dockerfile_path, root_pyproject_path, backend_pyproject_path):
        if not required.is_file():
            problems.append(f"missing required file: {required.relative_to(repo_root)}")
    if problems:
        return problems

    dockerfile_text = dockerfile_path.read_text(encoding="utf-8")
    stages = parse_stages(dockerfile_text)
    if not stages:
        return [f"{dockerfile_rel}: defines no FROM stages"]

    by_name = {stage.name: stage for stage in stages if stage.name is not None}
    ignore_patterns = _load_dockerignore_patterns(repo_root)

    # 1. Local COPY sources exist and are not excluded by .dockerignore.
    for stage in stages:
        label = stage.name or stage.base
        for inst in stage.instructions:
            if not inst.upper().startswith("COPY "):
                continue
            has_from, sources = _parse_copy_sources(inst)
            if has_from:
                from_match = re.search(r"--from=([A-Za-z0-9_.-]+)", inst)
                if from_match is not None and from_match.group(1) not in by_name:
                    problems.append(
                        f"{dockerfile_rel} [{label}]: COPY references unknown stage "
                        f"{from_match.group(1)!r}"
                    )
                continue
            if not sources:
                problems.append(f"{dockerfile_rel} [{label}]: malformed COPY instruction {inst!r}")
                continue
            for src in sources:
                candidate = repo_root / src
                if not candidate.exists():
                    problems.append(
                        f"{dockerfile_rel} [{label}]: COPY source {src!r} does not exist"
                    )
                elif _is_dockerignored(src, ignore_patterns):
                    problems.append(
                        f"{dockerfile_rel} [{label}]: COPY source {src!r} is dockerignored"
                    )

    # 2. Every uv workspace member has metadata + src COPY lines in workspace-base.
    root_toml = tomllib.loads(root_pyproject_path.read_text(encoding="utf-8"))
    members = root_toml.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])
    ws_base = by_name.get("workspace-base")
    if ws_base is None:
        problems.append(f"{dockerfile_rel}: missing shared 'workspace-base' stage")
    else:
        ws_text = "\n".join(ws_base.instructions)
        for member in members:
            if re.search(rf"\b{re.escape(member)}/(pyproject\.toml|README\.md)\b", ws_text) is None:
                problems.append(
                    f"{dockerfile_rel} [workspace-base]: missing metadata COPY for {member!r}"
                )
            if re.search(rf"\b{re.escape(member)}/src\b", ws_text) is None:
                problems.append(
                    f"{dockerfile_rel} [workspace-base]: missing src COPY for {member!r}"
                )

    # 3. backend/pyproject.toml isolation (`av` in `media`, `alembic` in `migrations`).
    backend_toml = tomllib.loads(backend_pyproject_path.read_text(encoding="utf-8"))
    project = backend_toml.get("project", {})
    core_deps = {_normalize_dep_name(item) for item in project.get("dependencies", [])}
    optional_deps = project.get("optional-dependencies", {})
    media_deps = {_normalize_dep_name(item) for item in optional_deps.get("media", [])}
    migration_deps = {_normalize_dep_name(item) for item in optional_deps.get("migrations", [])}

    if "av" in core_deps:
        problems.append(
            "backend/pyproject.toml: 'av' must not appear in core [project].dependencies"
        )
    if "av" not in media_deps:
        problems.append(
            "backend/pyproject.toml: 'av' must live in [project.optional-dependencies].media"
        )
    if "alembic" not in migration_deps:
        problems.append(
            "backend/pyproject.toml: 'alembic' must be declared under "
            "[project.optional-dependencies].migrations"
        )

    # 4. Validate all four runtime targets, dedicated builders, non-root user, and final stage.
    if stages[-1].name != "all-in-one":
        problems.append(
            f"{dockerfile_rel}: final default stage must be 'all-in-one' "
            f"(found {stages[-1].name!r})"
        )

    for runtime_name, builder_name in EXPECTED_RUNTIME_TARGETS:
        rt_stage = by_name.get(runtime_name)
        b_stage = by_name.get(builder_name)
        if rt_stage is None:
            problems.append(f"{dockerfile_rel}: missing runtime target {runtime_name!r}")
            continue
        if b_stage is None:
            problems.append(f"{dockerfile_rel}: missing builder stage {builder_name!r}")
            continue
        rt_body = "\n".join(rt_stage.instructions)
        if f"--from={builder_name}" not in rt_body or "/app/.venv" not in rt_body:
            problems.append(
                f"{dockerfile_rel} [{runtime_name}]: must copy /app/.venv from {builder_name!r}"
            )
        if "USER 10001:10001" not in rt_body:
            problems.append(f"{dockerfile_rel} [{runtime_name}]: must enforce USER 10001:10001")

    # 5. Stage-specific package & extra isolation rules.
    control_builder = by_name.get("builder-control")
    if control_builder is not None:
        c_body = "\n".join(control_builder.instructions)
        if "--package speechnexus-backend" not in c_body:
            problems.append(
                f"{dockerfile_rel} [builder-control]: must sync '--package speechnexus-backend'"
            )
        if "--extra migrations" not in c_body:
            problems.append(f"{dockerfile_rel} [builder-control]: missing '--extra migrations'")
        for forbidden in (
            "--extra media",
            "--all-extras",
            "--all-packages",
            "speechnexus-media",
            "speechnexus-asset-inspector",
            "cpu-vad",
        ):
            if forbidden in c_body:
                problems.append(
                    f"{dockerfile_rel} [builder-control]: forbidden dependency/flag {forbidden!r}"
                )

    media_builder = by_name.get("builder-workbench-media")
    if media_builder is not None:
        m_body = "\n".join(media_builder.instructions)
        for required_flag in (
            "--package speechnexus-backend",
            "--extra media",
            "--extra migrations",
        ):
            if required_flag not in m_body:
                problems.append(
                    f"{dockerfile_rel} [builder-workbench-media]: missing {required_flag!r}"
                )
        if "cpu-vad" in m_body:
            problems.append(
                f"{dockerfile_rel} [builder-workbench-media]: forbids cpu-vad requirements"
            )

    gateway_builder = by_name.get("builder-gateway")
    if gateway_builder is not None:
        g_body = "\n".join(gateway_builder.instructions)
        if "--package speechnexus-gateway" not in g_body:
            problems.append(
                f"{dockerfile_rel} [builder-gateway]: must sync '--package speechnexus-gateway'"
            )
        if "cpu-vad-requirements.txt" not in g_body:
            problems.append(
                f"{dockerfile_rel} [builder-gateway]: must install hash-pinned cpu-vad requirements"
            )
        for forbidden_gw in ("--all-packages", "speechnexus-backend"):
            if forbidden_gw in g_body:
                problems.append(
                    f"{dockerfile_rel} [builder-gateway]: must not pull {forbidden_gw!r}"
                )

    return problems


def run_selftest(repo_root: Path) -> list[str]:
    """Run negative-injection checks against temporary copies of the repo config."""
    failures: list[str] = []
    baseline = validate_repository(repo_root)
    if baseline:
        return [f"selftest baseline failed: {item}" for item in baseline]

    dockerfile_orig = (repo_root / "deploy/images/python.Dockerfile").read_text(encoding="utf-8")
    root_toml_orig = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    backend_toml_orig = (repo_root / "backend/pyproject.toml").read_text(encoding="utf-8")

    mutations: tuple[tuple[str, str, str], ...] = (
        (
            "nonexistent_copy_source",
            dockerfile_orig + "\nCOPY deploy/does-not-exist.txt /tmp/ghost.txt\n",
            backend_toml_orig,
        ),
        (
            "av_leaked_into_core_dependencies",
            dockerfile_orig,
            backend_toml_orig.replace(
                'dependencies = [\n  "fastapi',
                'dependencies = [\n  "av>=19,<20",\n  "fastapi',
                1,
            ),
        ),
        (
            "media_extra_leaked_into_control_target",
            dockerfile_orig.replace(
                "--package speechnexus-backend --extra migrations --no-dev",
                "--package speechnexus-backend --extra migrations --extra media --no-dev",
                1,
            ),
            backend_toml_orig,
        ),
        (
            "migrations_extra_dropped_from_control_target",
            dockerfile_orig.replace(
                "--package speechnexus-backend --extra migrations --no-dev",
                "--package speechnexus-backend --no-dev",
                1,
            ),
            backend_toml_orig,
        ),
        (
            "all_in_one_not_final_stage",
            dockerfile_orig + "\nFROM runtime-base AS trailing-stage\nUSER 10001:10001\n",
            backend_toml_orig,
        ),
    )

    with tempfile.TemporaryDirectory() as tmp:
        sandbox = Path(tmp)
        # Materialize minimal file tree required by COPY assertions.
        (sandbox / "pyproject.toml").write_text(root_toml_orig, encoding="utf-8")
        (sandbox / "uv.lock").write_text("", encoding="utf-8")
        (sandbox / "deploy/images").mkdir(parents=True, exist_ok=True)
        (sandbox / "deploy/engines/cpu-vad").mkdir(parents=True, exist_ok=True)
        (sandbox / "deploy/engines/cpu-vad/requirements.txt").write_text("", encoding="utf-8")
        root_toml = tomllib.loads(root_toml_orig)
        for member in (
            root_toml.get("tool", {}).get("uv", {}).get("workspace", {}).get("members", [])
        ):
            (sandbox / member / "src").mkdir(parents=True, exist_ok=True)
            (sandbox / member / "pyproject.toml").write_text("", encoding="utf-8")
            (sandbox / member / "README.md").write_text("", encoding="utf-8")
        (sandbox / "packages/media/source-inventory.json").write_text("{}", encoding="utf-8")
        (sandbox / "packages/portable-sql/schema").mkdir(parents=True, exist_ok=True)
        (sandbox / "packages/portable-sql/statements").mkdir(parents=True, exist_ok=True)

        for case_name, mutated_dockerfile, mutated_backend_toml in mutations:
            (sandbox / "deploy/images/python.Dockerfile").write_text(
                mutated_dockerfile, encoding="utf-8"
            )
            (sandbox / "backend/pyproject.toml").write_text(mutated_backend_toml, encoding="utf-8")
            detected = validate_repository(sandbox)
            if not detected:
                failures.append(f"selftest mutation {case_name!r} unexpectedly passed")

    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="Repository root directory",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run negative-injection self-tests before exiting",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    if args.selftest:
        selftest_failures = run_selftest(root)
        if selftest_failures:
            for item in selftest_failures:
                print(f"SELFTEST FAIL: {item}", file=sys.stderr)
            return 1
        print("SELFTEST OK: 5 negative-injection cases rejected as expected")
        return 0

    problems = validate_repository(root)
    if problems:
        for item in problems:
            print(f"DOCKER CONTEXT FAIL: {item}", file=sys.stderr)
        return 1
    print(
        "DOCKER CONTEXT OK: 4 targets (runtime-control, runtime-workbench-media, "
        "runtime-gateway, all-in-one) and PyAV optional-extra isolation verified"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
