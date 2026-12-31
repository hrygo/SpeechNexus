#!/usr/bin/env python3
"""Check every approved image digest against what its runtime actually reports.

#1244: the Docker image ID and Kubernetes Pod imageID need distinct approvals.
The digest behind either identifier depends on the runtime and image format.
Compare each identifier at its own source, even when both are SHA-256 digests.

#1273: today only ``prepare`` discovers a mismatch, and it reports it as a
quarantine code long after deployment. This check runs at deployment time instead: it
reads the human-maintained ``deploy/cluster/image-inventory.json`` plus the approved
templates, and names every disagreement -- template digest vs the runtime's own
report, an image the runtime never reported, a ``digest_kind`` that contradicts its
runtime, or two approvals for the same image and runtime.

Two observation sources, same rule:

- ``--observations <file>``: a captured snapshot
  ``{"<reference>": {"docker"|"containerd": ["<digest>", ...]}}`` (a single digest
  string is also accepted), so CI and an offline audit can run without a runtime;
- ``--live``: ask this host's runtimes (``docker image inspect`` and the cluster's
  reported ``imageID`` via ``kubectl``). Because a live observation describes *the
  cluster this kubeconfig points at*, ``--live`` requires ``--expect-context``: the
  check reads ``kubectl config current-context`` first and refuses, with nothing
  observed, unless it is the context named. A local kubeconfig that happens to point at
  another cluster (``docker-desktop`` beside the deployment context) is otherwise a
  silent wrong-object answer -- the same class of mistake as applying a manifest to the
  wrong cluster (#1274).

References are compared in their shortened form: kubernetes reports Hub-style names fully
qualified (``docker.io/library/speechnexus-python:45b808ae-r1``) while the inventory and
``docker`` keep the short form, and both name the same image.

Exit codes: 0 every approved digest matches, 1 at least one disagreement (each one
printed as ``mismatch: ...``), 2 the inputs could not be read or the live check was
refused before observing anything (wrong kubeconfig context, missing
``--expect-context``).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_INVENTORY = ROOT / "deploy/cluster/image-inventory.json"
DEFAULT_TEMPLATES = ROOT / "deploy/cluster/compute/approved-templates.json"

# Preserve existing approvals and allow identifying the exact observation source.
DIGEST_KINDS = {
    "docker": ("docker_config", "docker_image_id"),
    "containerd": ("containerd_manifest", "containerd_pod_image_id"),
}
PAIRED_RUNTIMES: tuple[str, str] = ("containerd", "docker")
# Cross-plane shared images (built from python.Dockerfile and trimmed siblings) run
# under containerd on the app plane and under docker Compose on the compute plane, so
# the inventory must carry paired approvals for both runtimes (WS-4 S2.3 / #1244).
PAIRED_RUNTIME_REPOSITORIES: tuple[str, ...] = ("speechnexus-python",)
DIGEST_LENGTH = len("sha256:") + 64
DIGEST_HEX = frozenset("0123456789abcdef")

# Kubernetes qualifies Hub-style references; docker and the inventory need not.
_QUALIFIERS = ("docker.io/library/", "docker.io/", "library/")


def normalize_reference(reference: str) -> str:
    for qualifier in _QUALIFIERS:
        if reference.startswith(qualifier):
            return reference[len(qualifier) :]
    return reference


def repository_name(reference: str) -> str:
    """Short repository name without registry prefix, tag, or digest."""
    without_digest = normalize_reference(reference).split("@", 1)[0]
    last_segment = without_digest.rsplit("/", 1)[-1]
    return last_segment.split(":", 1)[0]


def requires_paired_runtimes(
    reference: str,
    paired_repositories: Iterable[str] = PAIRED_RUNTIME_REPOSITORIES,
) -> bool:
    """Whether ``reference`` belongs to a cross-plane dual-runtime image family."""
    repo = repository_name(reference)
    return any(repo == family or repo.startswith(f"{family}-") for family in paired_repositories)


def load_json(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text())
    if not isinstance(document, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return document


def verify(
    inventory: dict[str, Any],
    templates: dict[str, Any],
    observations: dict[str, Any],
    *,
    paired_repositories: Iterable[str] = PAIRED_RUNTIME_REPOSITORIES,
) -> list[str]:
    """Every disagreement the deployment-time check can name, in reading order."""
    problems: list[str] = []
    if "schema" in inventory and inventory.get("schema") != 1:
        problems.append(f"inventory schema is {inventory.get('schema')!r}; expected 1")
    # Compare in the shortened form: whoever captured the report may have kept the
    # cluster's fully qualified spelling.
    evidence: dict[tuple[str, str], set[str]] = {}
    for obs_ref, value in observations.items():
        if not isinstance(value, dict):
            problems.append(f"{obs_ref}: runtime observations must be an object")
            continue
        for obs_runtime, reported in value.items():
            digests = [reported] if isinstance(reported, str) else reported
            if not isinstance(digests, list) or not all(isinstance(d, str) for d in digests):
                problems.append(f"{obs_ref} ({obs_runtime}): expected observed image ID strings")
                continue
            evidence.setdefault((normalize_reference(obs_ref), obs_runtime), set()).update(digests)
    approved: dict[str, dict[str, str]] = {}
    display_references: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    for entry in inventory.get("images", []):
        if not isinstance(entry, dict):
            problems.append(f"inventory entry must be an object: {entry!r}")
            continue
        reference = entry.get("reference")
        runtime = entry.get("runtime")
        kind = entry.get("digest_kind")
        digest = entry.get("digest")
        if not isinstance(reference, str) or runtime not in DIGEST_KINDS:
            problems.append(f"inventory entry has no usable reference/runtime: {entry!r}")
            continue
        normalized = normalize_reference(reference)
        display_references.setdefault(normalized, reference)
        if (normalized, runtime) in seen:
            problems.append(f"{reference} ({runtime}): approved twice; keep one row")
            continue
        seen.add((normalized, runtime))
        expected_kinds = DIGEST_KINDS[runtime]
        if kind not in expected_kinds:
            problems.append(
                f"{reference} ({runtime}): digest_kind is {kind!r}, but {runtime} reports "
                f"one of {expected_kinds!r}"
            )
            continue
        if (
            not isinstance(digest, str)
            or not digest.startswith("sha256:")
            or len(digest) != DIGEST_LENGTH
            or not set(digest.removeprefix("sha256:")) <= DIGEST_HEX
        ):
            problems.append(f"{reference} ({runtime}): digest {digest!r} is not a sha256 digest")
            continue
        approved.setdefault(normalized, {})[runtime] = digest
        observed = evidence.get((normalized, runtime), set())
        if not observed:
            problems.append(
                f"{reference} ({runtime}): the {runtime} runtime never reported this image, "
                "so its approved digest is unverified"
            )
            continue
        if observed != {digest}:
            problems.append(
                f"{reference} ({runtime}): the runtime reports {', '.join(sorted(observed))}, "
                f"the inventory approves {digest}"
            )

    for normalized, raw_reference in display_references.items():
        if not requires_paired_runtimes(raw_reference, paired_repositories):
            continue
        present = approved.get(normalized, {})
        missing = [runtime for runtime in PAIRED_RUNTIMES if runtime not in present]
        if missing:
            problems.append(
                f"{raw_reference}: cross-plane shared image requires paired "
                f"('containerd', 'docker') approvals in the inventory; missing "
                f"{', '.join(missing)}"
            )

    for template in templates.get("templates", []):
        name = template.get("template_id") or "<unnamed template>"
        reference = template.get("image_reference")
        digest = template.get("image_digest")
        runtimes = approved.get(normalize_reference(str(reference))) or {}
        # An engine template becomes a Pod, so its identity is what containerd reports.
        containerd = runtimes.get("containerd")
        if containerd is None:
            problems.append(
                f"template {name}: {reference} has no containerd approval in the inventory"
            )
            continue
        if digest != containerd:
            hint = (
                " (that is the docker config digest, not the containerd manifest digest)"
                if digest == runtimes.get("docker")
                else ""
            )
            problems.append(
                f"template {name}: image_digest {digest} is not what containerd reports for "
                f"{reference}{hint}; containerd reports {containerd}"
            )
    return problems


def verify_committed_inventory(
    inventory: dict[str, Any],
    templates: dict[str, Any],
    *,
    paired_repositories: Iterable[str] = PAIRED_RUNTIME_REPOSITORIES,
) -> list[str]:
    """Offline structural, template-parity, and paired-runtime gate for CI ``guards``."""
    problems: list[str] = []
    if inventory.get("schema") != 1:
        problems.append(f"inventory schema is {inventory.get('schema')!r}; expected 1")
    images = inventory.get("images")
    if not isinstance(images, list) or not images:
        problems.append("inventory must declare a non-empty 'images' list")
        return problems
    self_observations: dict[str, dict[str, str | list[str]]] = {}
    has_paired_family = False
    for entry in images:
        if not isinstance(entry, dict):
            continue
        reference = entry.get("reference")
        runtime = entry.get("runtime")
        digest = entry.get("digest")
        observed_from = entry.get("observed_from")
        if not isinstance(observed_from, str) or not observed_from.strip():
            problems.append(
                f"{reference or '<unknown>'} ({runtime}): missing non-empty 'observed_from'"
            )
        if "unit" in entry and (not isinstance(entry["unit"], str) or not entry["unit"].strip()):
            problems.append(f"{reference or '<unknown>'} ({runtime}): 'unit' must not be empty")
        if isinstance(reference, str) and requires_paired_runtimes(reference, paired_repositories):
            has_paired_family = True
        if isinstance(reference, str) and isinstance(runtime, str) and isinstance(digest, str):
            self_observations.setdefault(reference, {})[runtime] = digest
    if tuple(paired_repositories) and not has_paired_family:
        problems.append(
            "inventory declares no image for required dual-runtime families: "
            + ", ".join(paired_repositories)
        )
    schema_free_inventory = dict(inventory)
    schema_free_inventory.pop("schema", None)
    problems.extend(
        verify(
            schema_free_inventory,
            templates,
            self_observations,
            paired_repositories=paired_repositories,
        )
    )
    return problems


class ContextRefusedError(RuntimeError):
    """The live check refuses to observe a cluster its caller did not name."""


def current_context() -> str:
    """The kubeconfig context ``kubectl`` would use for the next command."""
    return _run(["kubectl", "config", "current-context"])


def require_context(expected: str) -> None:
    """Refuse before any observation unless ``kubectl`` currently targets ``expected``.

    This is the only place the rule lives: ``--live`` calls it first, so no
    ``docker``/``kubectl`` inspection runs against an unnamed cluster. The message
    names both contexts and the recovery, because "it inspected a cluster I did not
    mean" must be readable from the output alone.
    """
    observed = current_context()
    if observed != expected:
        raise ContextRefusedError(
            f"refusing --live: kubectl's current context is {observed!r}, "
            f"not the expected {expected!r}; nothing was observed. "
            f"Run `kubectl config use-context {expected}` first, or pass the context "
            "this kubeconfig really points at."
        )


def _run(command: list[str]) -> str:
    result = subprocess.run(command, text=True, capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f"{' '.join(command)} failed: {result.stdout + result.stderr}".strip())
    return result.stdout.strip()


def docker_observation(reference: str) -> str:
    return _run(["docker", "image", "inspect", "--format", "{{.Id}}", reference])


def containerd_observations(namespace: str) -> dict[str, set[str]]:
    """All image IDs for a reference in active Pods, including their init containers."""
    payload = _run(["kubectl", "-n", namespace, "get", "pods", "-o", "json"])
    observed: dict[str, set[str]] = {}
    for pod in json.loads(payload).get("items", []):
        pod_status = pod.get("status", {})
        if pod_status.get("phase") in ("Succeeded", "Failed"):
            continue
        for spec_key, status_key in (
            ("containers", "containerStatuses"),
            ("initContainers", "initContainerStatuses"),
        ):
            declared = {item["name"]: item["image"] for item in pod["spec"].get(spec_key) or ()}
            for status in pod_status.get(status_key) or ():
                image = declared.get(status["name"])
                image_id = status.get("imageID")
                if image and image_id:
                    digest = image_id.rsplit("@", 1)[-1].split("://", 1)[-1]
                    observed.setdefault(normalize_reference(image), set()).add(digest)
    return observed


def running_docker_observations() -> dict[str, set[str]]:
    """Match a running container's requested reference to its actual image ID."""
    containers = _run(["docker", "ps", "--quiet", "--no-trunc"]).split()
    if not containers:
        return {}
    rows = _run(
        [
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            "{{.Config.Image}} {{.Image}}",
            *containers,
        ]
    )
    observed: dict[str, set[str]] = {}
    for row in rows.splitlines():
        reference, digest = row.split()
        observed.setdefault(normalize_reference(reference), set()).add(digest)
    return observed


def live_observations(
    inventory: dict[str, Any], namespace: str, *, expected_context: str
) -> dict[str, dict[str, str | list[str]]]:
    """Ask each runtime this host can reach after checking the intended cluster context."""
    require_context(expected_context)
    cluster: dict[str, set[str]] | None = None
    running_docker: dict[str, set[str]] | None = None
    observations: dict[str, dict[str, str | list[str]]] = {}
    for entry in inventory.get("images", []):
        reference = entry.get("reference")
        runtime = entry.get("runtime")
        if not isinstance(reference, str):
            continue
        normalized = normalize_reference(reference)
        if runtime == "docker" and entry.get("digest_kind") == "docker_config":
            observations.setdefault(reference, {})["docker"] = docker_observation(reference)
        elif runtime == "docker":
            if running_docker is None:
                running_docker = running_docker_observations()
            if image_ids := running_docker.get(normalized):
                observations.setdefault(reference, {})["docker"] = sorted(image_ids)
        elif runtime == "containerd":
            if cluster is None:
                cluster = containerd_observations(namespace)
            if image_ids := cluster.get(normalized):
                observations.setdefault(reference, {})["containerd"] = sorted(image_ids)
    return observations


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check approved image digests against the digests their runtime reports"
    )
    parser.add_argument("--inventory", default=str(DEFAULT_INVENTORY))
    parser.add_argument("--templates", default=str(DEFAULT_TEMPLATES))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--observations", help="captured snapshot of runtime reports")
    source.add_argument("--live", action="store_true", help="ask this host's runtimes")
    source.add_argument(
        "--check-inventory",
        action="store_true",
        help="verify committed inventory schema, template parity, and paired dual-runtime entries",
    )
    parser.add_argument("--namespace", default="speechnexus", help="with --live: Pod namespace")
    parser.add_argument(
        "--expect-context",
        required=False,
        help=(
            "with --live: the kubeconfig context kubectl must currently target; "
            "the check refuses, observing nothing, when it does not match"
        ),
    )
    options = parser.parse_args(list(argv) if argv is not None else None)

    if options.live and not options.expect_context:
        print(
            "cannot read the inputs: --live requires --expect-context, because a live "
            "observation describes whichever cluster this kubeconfig points at",
            file=sys.stderr,
        )
        return 2
    if options.expect_context and not options.live:
        print(
            "cannot read the inputs: --expect-context is only meaningful with --live",
            file=sys.stderr,
        )
        return 2
    try:
        inventory = load_json(Path(options.inventory))
        templates = load_json(Path(options.templates))
        if options.check_inventory:
            problems = verify_committed_inventory(inventory, templates)
            for problem in problems:
                print(f"mismatch: {problem}")
            if problems:
                return 1
            count = len(inventory.get("images", []))
            print(
                f"ok: {count} committed inventory approval(s) "
                "and paired runtime invariants verified"
            )
            return 0
        observations = (
            load_json(Path(options.observations))
            if options.observations
            else live_observations(
                inventory,
                options.namespace,
                expected_context=options.expect_context,
            )
        )
    except ContextRefusedError as error:
        # A refusal is not an unreadable input: it must read as a refusal, naming the
        # context that would have been observed.
        print(str(error), file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError) as error:
        print(f"cannot read the inputs: {error}", file=sys.stderr)
        return 2

    problems = verify(inventory, templates, observations)
    for problem in problems:
        print(f"mismatch: {problem}")
    if problems:
        return 1
    count = len(inventory.get("images", []))
    print(f"ok: {count} approved digest(s) match what their runtime reports")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
