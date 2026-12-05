"""Periodic runtime health: one JSON line, one verdict per check, non-zero on problems.

The product already answers every one of these questions somewhere -- admission names
quarantined slots, the lease reconciler owns the "reserved and unreachable" predicate,
the cancellation ledger owns ``exhausted``, ``controller_head`` owns the generation
disagreement sentence, ``render_compute`` owns the compute-plane tags, and
``verify-image-inventory.py`` owns the approved-digest comparison. This command must
not restate any of them: each check below *calls* the existing judgement and only
decides how its answer is presented, because a second copy of a rule makes two
authorities that can disagree (``docs/prd.md`` 判据纪律, "不变量只有一个定义点").

Output contract, stable enough for a log query and one line by construction::

    {"event":"runtime_check","schema":1,"at_us":...,"problems":[],
     "checks":[{"check":"quarantine","status":"ok","problems":[],"facts":{...}}, ...]}

``status`` is ``ok``, ``problem``, ``unavailable`` (an identity this deployment *does*
wire could not be read, so no verdict is claimed), ``not_configured`` (the deployment
never wired that identity: a coverage gap to report, not an outage) or ``host_only``
(the fact lives on the operator host, so this run cannot see it).

``unavailable`` and ``not_configured`` are deliberately different conclusions. A
deployment without the optional cancellation-debt reader has no ledger facts to read;
calling that "unavailable" makes the CronJob red forever, and a permanently red
sentinel is worse than an honest coverage gap. An identity that is wired but cannot be
read (permissions, connection) stays ``unavailable`` -- that one *is* an alarm.

Exit codes: ``0`` every evaluated check is clean, ``1`` at least one problem, ``3`` a
dependency this deployment wires was unreadable (the failed Job is the alarm), ``4``
usage.

Seven checks, and the judgement each one delegates to:

``quarantine``           ``quarantined_leases`` + ``quarantined_attempt_count``
``unsettled_leases``     ``lease_reconciliation_sql.candidate_rows``
``abandoned_judgments``  ``abandoned_judgments`` + the ``judged_at_us`` invariant
``image_parity``         ``init-env.render_compute`` + the parsed runtime facts
``generation_agreement`` ``readiness.generation_agreement_rows`` +
                          ``controller_head.generation_disagreement``
``live_inventory``       ``verify-image-inventory.verify`` over live observations
``engine_reachability``  one bounded ``GET`` of ``SPEECHNEXUS_ENGINE_HEALTH_URL``

Host-only facts (``image_parity``, ``live_inventory``) are captured by
``--capture-host-facts`` on the operator host and read back with ``--host-facts``; the
same binary evaluates them, so there is one implementation, not an in-cluster one and
a host one.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from types import ModuleType
from typing import Any, Final, TextIO

from speechnexus_backend.controller_head import (
    ADOPTION_COMMAND,
    NodeInstanceHead,
    generation_disagreement,
)
from speechnexus_backend.engine_readiness import generation_agreement_rows
from speechnexus_backend.speech.domain.quarantine_visibility import QuarantinedLease
from speechnexus_backend.speech.infrastructure.job_cancellation_reconciliation_postgres import (
    abandoned_judgments,
)
from speechnexus_backend.speech.infrastructure.lease_reconciliation_sql import (
    candidate_rows,
)
from speechnexus_backend.speech.infrastructure.quarantine_release_postgres import (
    quarantined_attempt_count,
    quarantined_leases,
)
from speechnexus_portable_sql.clock import ClockReader
from speechnexus_portable_sql.clock import now_us as now_us_for
from speechnexus_portable_sql.psycopg_driver import connect as portable_connect
from speechnexus_portable_sql.vendor import dict_row

EVENT: Final = "runtime_check"
SCHEMA: Final = 1

EXIT_CLEAN: Final = 0
EXIT_PROBLEMS: Final = 1
EXIT_UNAVAILABLE: Final = 3
EXIT_USAGE: Final = 4

DEFAULT_SCHEMA_NAME: Final = "speech"
DEFAULT_LEASE_LIMIT: Final = 256
DEFAULT_WARNING_SECONDS: Final = 21_600

#: The release identity already holds SELECT on the admission lease/attempt rows.
RELEASE_DSN_VARIABLE: Final = "SPEECHNEXUS_QUARANTINE_RELEASE_DATABASE_URL"
#: The readiness identity reads ``engine_instances`` and ``runtime_instance_heads``.
READINESS_DSN_VARIABLE: Final = "SPEECHNEXUS_DATABASE_URL"
#: The optional read-only cancellation identity holds SELECT on the ledger.
CANCELLATION_DSN_VARIABLE: Final = "SPEECHNEXUS_READINESS_CANCELLATION_DSN"
#: The engine's own health URL, as rendered into every app-plane workload.
ENGINE_HEALTH_VARIABLE: Final = "SPEECHNEXUS_ENGINE_HEALTH_URL"
#: A health answer is bounded: an unreachable engine must fail this check quickly.
DEFAULT_ENGINE_TIMEOUT_SECONDS: Final = 5.0

CHECK_NAMES: Final = (
    "quarantine",
    "unsettled_leases",
    "abandoned_judgments",
    "image_parity",
    "generation_agreement",
    "live_inventory",
    "engine_reachability",
)

HOST_ONLY_REASON: Final = (
    "needs facts that exist only on the operator host (kubeconfig, docker, "
    ".runtime/cluster/*.env); run this command there, or pass --host-facts"
)


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One check's conclusion: nothing claimed beyond what was really read."""

    check: str
    status: str
    problems: tuple[str, ...] = ()
    facts: Mapping[str, Any] = field(default_factory=dict)

    def as_json(self) -> dict[str, Any]:
        return {
            "check": self.check,
            "status": self.status,
            "problems": list(self.problems),
            "facts": dict(self.facts),
        }


def _verdict(
    check: str, problems: Sequence[str], facts: Mapping[str, Any], *, status: str | None = None
) -> CheckResult:
    resolved = status or ("problem" if problems else "ok")
    return CheckResult(check=check, status=resolved, problems=tuple(problems), facts=dict(facts))


# --- the checks ---------------------------------------------------------------

LeaseReader = Callable[[Any], tuple[QuarantinedLease, ...]]
AttemptCounter = Callable[[Any], int]
EligibleReader = Callable[..., tuple[dict[str, Any], ...]]
AbandonedReader = Callable[[Any], tuple[dict[str, Any], ...]]


def check_quarantine(
    cursor: Any,
    *,
    read_leases: LeaseReader = quarantined_leases,
    count_attempts: AttemptCounter = quarantined_attempt_count,
) -> CheckResult:
    """① Slots an unresolved commit holds; name the instance, generation and release."""
    leases = read_leases(cursor)
    attempts = count_attempts(cursor)
    problems = [
        (
            f"instance {lease.instance_id} generation {lease.instance_generation} holds "
            f"{lease.reserved_slots} quarantined slot(s) for operation "
            f"{lease.operation_id} (attempt {lease.attempt_id}): retrying cannot free it; "
            f"release it with `{lease.check_command}` then `{lease.confirm_command}`"
        )
        for lease in leases
    ]
    return _verdict(
        "quarantine",
        problems,
        {
            "quarantined_leases": len(leases),
            "quarantined_slots": sum(lease.reserved_slots for lease in leases),
            "quarantined_attempts": attempts,
        },
    )


def check_unsettled_leases(
    cursor: Any,
    *,
    now_us: int,
    limit: int,
    read_candidates: EligibleReader = candidate_rows,
) -> CheckResult:
    """② ``reserved`` leases past their deadline that no dispatch can reach."""
    rows = read_candidates(cursor, now_us=now_us, limit=limit)
    problems = [
        (
            f"lease {row['lease_id']} for operation {row['operation_id']} (attempt "
            f"{row['attempt_id']}, stage {row['stage_id']}) reserved {row['reserved_slots']} "
            "slot(s) and is past its deadline with no dispatch able to reach it; the "
            "reconciler returns it, and until then admission counts it"
        )
        for row in rows
    ]
    return _verdict(
        "unsettled_leases",
        problems,
        {
            "eligible": len(rows),
            "limit": limit,
            "reserved_slots": sum(int(row["reserved_slots"]) for row in rows),
            "truncated": len(rows) >= limit,
        },
    )


def check_abandoned_judgments(
    cursor: Any, *, read_ledger: AbandonedReader = abandoned_judgments
) -> CheckResult:
    """③ ``exhausted`` rows and their audit instant; a missing instant is the defect."""
    rows = read_ledger(cursor)
    instants = [int(row["judged_at_us"]) for row in rows if row["judged_at_us"] is not None]
    missing = [str(row["job_id"]) for row in rows if row["judged_at_us"] is None]
    problems = [
        (
            f"job {job_id} was abandoned (last_outcome='exhausted') without a recorded "
            f"judgement instant; the audit answer to 'when did the system stop retrying' "
            f"is missing for it. Migration 0073 owns that column: re-run "
            f"`speechnexus-job-migrate` and inspect the row"
        )
        for job_id in missing
    ]
    return _verdict(
        "abandoned_judgments",
        problems,
        {
            "exhausted": len(rows),
            "latest_judged_at_us": max(instants) if instants else None,
            "missing_judged_at_us": len(missing),
            "adoption_command": ADOPTION_COMMAND,
        },
    )


# --- host facts ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HostFacts:
    """The values ``--capture-host-facts`` recorded; every field is optional."""

    versions_env: str | None = None
    compose_env: str | None = None
    compute_env: str | None = None
    app_pods: Mapping[str, Any] | None = None
    app_workloads: Mapping[str, Any] | None = None
    compute_containers: Sequence[Mapping[str, Any]] | None = None
    compute_compose_images: Mapping[str, str] | None = None
    inventory: Mapping[str, Any] | None = None
    templates: Mapping[str, Any] | None = None
    observations: Mapping[str, Any] | None = None
    expect_context: str | None = None

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> HostFacts:
        return cls(
            versions_env=_optional_text(document.get("versions_env")),
            compose_env=_optional_text(document.get("compose_env")),
            compute_env=_optional_text(document.get("compute_env")),
            app_pods=_optional_mapping(document.get("app_pods")),
            app_workloads=_optional_mapping(document.get("app_workloads")),
            compute_containers=_optional_sequence(document.get("compute_containers")),
            compute_compose_images=_optional_mapping(document.get("compute_compose_images")),
            inventory=_optional_mapping(document.get("inventory")),
            templates=_optional_mapping(document.get("templates")),
            observations=_optional_mapping(document.get("observations")),
            expect_context=_optional_text(document.get("expect_context")),
        )

    def as_document(self) -> dict[str, Any]:
        return {
            "versions_env": self.versions_env,
            "compose_env": self.compose_env,
            "compute_env": self.compute_env,
            "app_pods": self.app_pods,
            "app_workloads": self.app_workloads,
            "compute_containers": None
            if self.compute_containers is None
            else list(self.compute_containers),
            "compute_compose_images": self.compute_compose_images,
            "inventory": self.inventory,
            "templates": self.templates,
            "observations": self.observations,
            "expect_context": self.expect_context,
        }


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _optional_mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, dict) else None


def _optional_sequence(value: object) -> Sequence[Mapping[str, Any]] | None:
    if not isinstance(value, list):
        return None
    return tuple(item for item in value if isinstance(item, dict))


def check_engine_reachability(
    url: str,
    *,
    timeout_seconds: float = DEFAULT_ENGINE_TIMEOUT_SECONDS,
    opener: Callable[[str, float], int] | None = None,
) -> CheckResult:
    """The file-ASR engine answers its own health URL from *this* network position.

    The fact boundary is deliberate and narrow: this process dials the engine and
    reports what it saw. It is not the gateway's view (the gateway probes its own
    configured endpoint into ``/engine-reachability``); it is the cluster's view, and
    the two are different hops. A deployment that sets no URL has no fact source at
    all -- that is ``unavailable``, never a silent pass, so removing the wire turns
    this check red instead of green.
    """
    if not url:
        return _verdict(
            "engine_reachability",
            (),
            {"reason": f"this deployment does not set {ENGINE_HEALTH_VARIABLE}"},
            status="unavailable",
        )
    started = time.monotonic()
    try:
        status_code = (opener or _http_health_status)(url, timeout_seconds)
    except Exception as error:
        elapsed_ms = round((time.monotonic() - started) * 1000, 1)
        return _verdict(
            "engine_reachability",
            (
                f"the engine at {url} did not answer within {timeout_seconds:g}s "
                f"({type(error).__name__}, {elapsed_ms:.0f}ms)",
            ),
            {"url": url, "elapsed_ms": elapsed_ms, "error": type(error).__name__},
        )
    elapsed_ms = round((time.monotonic() - started) * 1000, 1)
    facts: dict[str, Any] = {"url": url, "status_code": status_code, "elapsed_ms": elapsed_ms}
    if status_code != 200:
        return _verdict(
            "engine_reachability",
            (f"the engine at {url} answered HTTP {status_code}, not 200",),
            facts,
        )
    return _verdict("engine_reachability", (), facts)


def _http_health_status(url: str, timeout_seconds: float) -> int:
    """One bounded GET; the URL is deployment configuration, never request input."""

    import urllib.error
    import urllib.request

    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as answer:
            return int(answer.status)
    except urllib.error.HTTPError as error:
        return int(error.code)


def check_image_parity(
    facts: HostFacts,
    *,
    repo_root: Path,
    parse_env: Callable[[str], dict[str, str]] | None = None,
    render_compute: Callable[[dict[str, str], dict[str, str]], str] | None = None,
) -> CheckResult:
    """④ Running and rendered images agree with the approved release."""
    if facts.versions_env is None or (
        facts.compute_env is None and facts.compute_compose_images is None
    ):
        return _verdict("image_parity", (), {"reason": HOST_ONLY_REASON}, status="host_only")
    parse = parse_env or _deployment_functions(repo_root)[0]
    render = render_compute or _deployment_functions(repo_root)[1]
    versions = parse(facts.versions_env)
    expected_versions = {"PYTHON_IMAGE": versions.get("PYTHON_IMAGE", "")}
    if versions.get("CONTROLLER_IMAGE"):
        expected_versions["CONTROLLER_IMAGE"] = versions["CONTROLLER_IMAGE"]
    else:
        expected_versions["CONTROLLER_IMAGE"] = (
            f"speechnexus-node-controller:{versions.get('REPO_SHA', '')}"
        )
    compute = parse(facts.compute_env) if facts.compute_env is not None else {}
    problems: list[str] = []
    compose = parse(facts.compose_env) if facts.compose_env is not None else {}
    rendered = parse(render(compose, versions)) if compose else {}
    expected_versions.update(
        (key, rendered.get(key, image)) for key, image in expected_versions.items()
    )
    if facts.compute_compose_images is None:
        for key, expected in expected_versions.items():
            actual = compute.get(key)
            if actual != expected:
                problems.append(
                    f"the compute face declares {key}={actual!r}, but versions.env renders "
                    f"{expected!r}; the two faces would run different tags"
                )
    declared = _declared_images(versions)
    for key, image in expected_versions.items():
        declared[_repository(image)] = (key, image)
    try:
        app_pins, compute_pins = _workload_image_pins(versions.get("WORKLOAD_IMAGE_PINS", "{}"))
    except ValueError as error:
        return _verdict("image_parity", (str(error),), {})
    workloads = {
        item["metadata"]["uid"]: item for item in (facts.app_workloads or {}).get("items", ())
    }
    problems.extend(_app_pin_problems(workloads, app_pins))
    if app_pins and facts.app_pods is None:
        problems.append("application Pods were not observed for WORKLOAD_IMAGE_PINS")
    problems.extend(_app_pod_problems(facts.app_pods, declared, app_pins, workloads))
    problems.extend(
        _compute_container_problems(
            facts.compute_containers, expected_versions, compute_pins, facts.compute_compose_images
        )
    )
    problems.extend(_declared_unobserved(declared, facts.app_pods, facts.compute_containers))
    return _verdict(
        "image_parity",
        problems,
        {
            "versions": expected_versions,
            "compute": {key: compute.get(key) for key in expected_versions},
            "app_pods_checked": _pod_count(facts.app_pods),
            "declared_images": len(declared),
            "compute_containers_checked": len(facts.compute_containers or ()),
            "compute_compose_services_checked": len(facts.compute_compose_images or ()),
            "pinned_app_workloads": len(app_pins),
            "pinned_compute_containers": len(compute_pins),
        },
    )


#: Waiting reasons a rollout produces on its way to Ready; reporting them would make
#: the check red for a few seconds after every correct release.
_BENIGN_WAITING = ("ContainerCreating", "PodInitializing")


def _repository(image: str) -> str:
    """The repository of an image reference, tolerating a registry port and a digest."""
    name = image.split("@", 1)[0]
    head, separator, tail = name.rpartition(":")
    if separator and "/" not in tail:
        return head
    return name


def _declared_images(versions: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """Every ``*_IMAGE`` versions.env declares, keyed by repository.

    The key set comes from the file, not from a second list here: a front end joins
    parity by being declared, so a new Deployment cannot be forgotten. This is what
    would have named the two Web images that pointed at tags nothing had built —
    ``image_parity`` used to compare only the Python image, so both Web Deployments
    sat in ``ImagePullBackOff`` for a day with the check still green.
    """
    declared: dict[str, tuple[str, str]] = {}
    for key, value in versions.items():
        if not key.endswith("_IMAGE"):
            continue
        image = (value or "").strip()
        if image:
            declared[_repository(image)] = (key, image)
    return declared


def _workload_image_pins(raw: str) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """Read named release pins from versions.env, independently of live observations."""

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate key {key!r}")
            result[key] = value
        return result

    def image_map(value: object) -> bool:
        return isinstance(value, dict) and all(
            key and isinstance(image, str) and image and not any(c.isspace() for c in image)
            for key, image in value.items()
        )

    try:
        pins = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(pins, dict) or pins.keys() - {"application", "compute"}:
            raise ValueError("expected application and/or compute maps")
        app, compute = pins.get("application", {}), pins.get("compute", {})
        if not isinstance(app, dict) or any(
            workload.partition("/")[0] not in ("Deployment", "CronJob", "StatefulSet", "DaemonSet")
            or not workload.partition("/")[2]
            or not images
            or not image_map(images)
            for workload, images in app.items()
        ):
            raise ValueError("application pins must name Kind/name and each container")
        if not image_map(compute):
            raise ValueError("compute pins must name each container")
    except ValueError as error:
        raise ValueError(f"invalid WORKLOAD_IMAGE_PINS: {error}") from error
    return app, compute


def _pod_spec_images(spec: Mapping[str, Any]) -> dict[str, str]:
    return {
        container["name"]: container["image"]
        for key in ("containers", "initContainers")
        for container in spec.get(key) or ()
    }


def _workload_name(item: Mapping[str, Any]) -> str:
    return f"{item['kind']}/{item['metadata']['name']}"


def _workload_spec(item: Mapping[str, Any]) -> Mapping[str, Any]:
    spec = item["spec"]
    if item["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    return (spec.get("template") or {}).get("spec") or {}


def _app_pin_problems(
    workloads: Mapping[str, Any], pins: Mapping[str, Mapping[str, str]]
) -> list[str]:
    published = {
        _workload_name(item): _pod_spec_images(_workload_spec(item)) for item in workloads.values()
    }
    return [
        f"app-plane {workload} container {name} declares {actual!r}, "
        f"but versions.env pins {expected!r}"
        for workload, expected_images in pins.items()
        for name, expected in expected_images.items()
        if (actual := published.get(workload, {}).get(name)) != expected
    ]


def _release_workload(item: Mapping[str, Any], workloads: Mapping[str, Any]) -> str | None:
    """Trace Pod → ReplicaSet → Deployment or Pod → Job → CronJob by controller UID."""
    for _ in range(2):
        owner = next(
            (ref for ref in item["metadata"].get("ownerReferences", ()) if ref.get("controller")),
            None,
        )
        if owner is None or (parent := workloads.get(owner.get("uid"))) is None:
            return None
        item = parent
        if item["kind"] not in ("ReplicaSet", "Job"):
            return _workload_name(item)
    return None


def _app_pod_problems(
    pods: Mapping[str, Any] | None,
    declared: Mapping[str, tuple[str, str]],
    pins: Mapping[str, Mapping[str, str]],
    workloads: Mapping[str, Any],
) -> list[str]:
    if pods is None or (not declared and not pins):
        return []
    problems: list[str] = []
    for item in pods.get("items") or ():
        status = item.get("status") or {}
        name = str((item.get("metadata") or {}).get("name", "?"))
        # A finished Job Pod is what *ran*, not what runs now: CronJob history keeps
        # the previous tag for hours after a release, and judging it would make every
        # upgrade report a parity problem until the history aged out.
        if str(status.get("phase", "")) in _TERMINAL_PHASES:
            continue
        overrides = pins.get(_release_workload(item, workloads) or "", {}) if pins else {}
        images = _pod_spec_images(item.get("spec", {}))
        for container_name in dict.fromkeys((*images, *overrides)):
            image = images.get(container_name)
            entry = declared.get(_repository(image or ""))
            expected = overrides.get(container_name, entry[1] if entry is not None else None)
            if expected is not None and image != expected:
                problems.append(
                    f"app-plane Pod {name} runs {container_name} on {image}, but "
                    f"versions.env declares {expected}"
                )
        # A Pod that cannot pull its (correctly tagged) image is exactly the shape that
        # stayed invisible: the tag agreed with versions.env, the image did not exist.
        for container_status in (
            *(status.get("containerStatuses") or ()),
            *(status.get("initContainerStatuses") or ()),
        ):
            waiting = (container_status.get("state") or {}).get("waiting") or {}
            reason = str(waiting.get("reason") or "")
            if not reason or reason in _BENIGN_WAITING:
                continue
            message = str(waiting.get("message") or "").strip()
            detail = f": {message}" if message else ""
            problems.append(
                f"app-plane Pod {name} container {container_status.get('name')} is not "
                f"running ({reason}){detail}"
            )
        if str(status.get("phase", "")) == "Pending" and not status.get("containerStatuses"):
            problems.append(
                f"app-plane Pod {name} is Pending with no container status yet; "
                f"`kubectl -n speechnexus describe pod {name}` names the scheduler or pull "
                f"reason"
            )
    return problems


def _compute_container_problems(
    containers: Sequence[Mapping[str, Any]] | None,
    expected: Mapping[str, str],
    pins: Mapping[str, str],
    compose_images: Mapping[str, str] | None,
) -> list[str]:
    defaults = {_repository(image): image for image in expected.values()}
    observed = {
        str(container.get("Names") or container.get("name") or ""): str(
            container.get("Image") or container.get("image") or ""
        )
        for container in containers or ()
    }
    declared = {name: defaults.get(_repository(image)) for name, image in observed.items()}
    declared.update(pins)
    problems = []
    for name, image in declared.items():
        if image is None:
            continue
        if observed.get(name) != image:
            problems.append(
                f"compute container {name!r} runs {observed.get(name)!r}, "
                f"but versions.env declares {image!r}"
            )
        if compose_images is not None and name in observed and compose_images.get(name) != image:
            if name not in compose_images:
                problems.append(f"cannot render the active Compose service for {name!r}")
            else:
                problems.append(
                    f"the active Compose service for {name!r} renders "
                    f"{compose_images[name]!r}, but versions.env declares {image!r}"
                )
    return problems


def _observed_repositories(
    pods: Mapping[str, Any] | None, containers: Sequence[Mapping[str, Any]] | None
) -> set[str]:
    """Every repository some Pod spec or compute container names, whatever its phase.

    Terminal Pods count: the image exists and did run, so a declaration it backs is not
    dangling. The point of the set is "does anything reference this declaration at all".
    """
    observed: set[str] = set()
    for item in (pods or {}).get("items") or ():
        for container in item.get("spec", {}).get("containers") or ():
            image = str(container.get("image", "")).strip()
            if image:
                observed.add(_repository(image))
    for container in containers or ():
        image = str(container.get("Image") or container.get("image") or "").strip()
        if image:
            observed.add(_repository(image))
    return observed


def _declared_unobserved(
    declared: Mapping[str, tuple[str, str]],
    pods: Mapping[str, Any] | None,
    containers: Sequence[Mapping[str, Any]] | None,
) -> list[str]:
    """A declaration nothing runs is a second authority drifting from the plane.

    The forward walk catches a Pod on a tag nothing declared; this one catches the
    other direction, so ``versions.env`` cannot grow an ``*_IMAGE`` that belongs to no
    Deployment, container or Job. Without it a typo in a key name reads as "declared and
    fine" while the unit it was meant to pin runs on whatever the manifest hard-codes.
    """
    if pods is None:
        return []
    observed = _observed_repositories(pods, containers)
    return [
        f"versions.env declares {key}={image} but no Pod or compute container runs it; "
        f"either the unit is missing from the manifests or the key is dead"
        for repository, (key, image) in sorted(declared.items())
        if repository not in observed
    ]


def _pod_count(pods: Mapping[str, Any] | None) -> int:
    return 0 if pods is None else len(pods.get("items") or ())


def check_generation_agreement(
    rows: Sequence[Mapping[str, Any]],
) -> CheckResult:
    """⑤ The ledger's instance generation and the node's prepared generation agree."""
    problems: list[str] = []
    for row in rows:
        head = NodeInstanceHead(
            instance_id=str(row["instance_id"]),
            current_generation=(
                None if row["current_generation"] is None else int(row["current_generation"])
            ),
            generation_high_water=(
                None if row["generation_high_water"] is None else int(row["generation_high_water"])
            ),
        )
        disagreement = generation_disagreement(
            int(row["instance_generation"]), head, node_id=str(row["host_node_id"])
        )
        if disagreement is not None:
            problems.append(f"{disagreement} (ledger repair: `{ADOPTION_COMMAND} --help`)")
    return _verdict(
        "generation_agreement",
        problems,
        {"ready_instances": len(rows), "disagreements": len(problems)},
    )


def check_live_inventory(
    facts: HostFacts, *, repo_root: Path, verify: Callable[..., list[str]] | None = None
) -> CheckResult:
    """⑥ The approved digest matches what each runtime reports (S4's implementation)."""
    if facts.inventory is None or facts.templates is None or facts.observations is None:
        return _verdict("live_inventory", (), {"reason": HOST_ONLY_REASON}, status="host_only")
    problems = (verify or _inventory_verify(repo_root))(
        facts.inventory, facts.templates, facts.observations
    )
    return _verdict(
        "live_inventory",
        problems,
        {
            "approved_images": len(facts.inventory.get("images") or ()),
            "expected_context": facts.expect_context,
        },
    )


# --- repo helpers (host only) ---------------------------------------------------


def _deployment_functions(
    repo_root: Path,
) -> tuple[Callable[[str], dict[str, str]], Callable[[dict[str, str], dict[str, str]], str]]:
    module = _load_script(repo_root / "deploy/cluster/init-env.py", "sn_init_env")
    return module.parse, module.render_compute


def _inventory_verify(repo_root: Path) -> Callable[..., list[str]]:
    module = _load_script(
        repo_root / "deploy/images/verify-image-inventory.py", "sn_verify_image_inventory"
    )
    verify: Callable[..., list[str]] = module.verify
    return verify


def _load_script(path: PurePath | Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - broken checkout
        raise ValueError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def capture_host_facts(repo_root: Path, *, expect_context: str) -> HostFacts:
    """Read the host-side facts once, so the same binary can judge them later."""
    runtime = repo_root / ".runtime/cluster"
    # One definition point: ``deploy/cluster/versions.env`` is where the tag is chosen
    # and ``init-env.py`` reads it from there (``VERSIONS = ROOT / "deploy/cluster/
    # versions.env"``). Looking for a copy under ``.runtime`` made every real capture
    # report ``versions_env: null`` and the parity check could never go green on a host.
    versions = repo_root / "deploy/cluster/versions.env"
    compose_env = runtime / "compose.env"
    compute_env = runtime / "compute.env"
    inventory = repo_root / "deploy/cluster/image-inventory.json"
    templates = repo_root / "deploy/cluster/compute/approved-templates.json"

    def read(path: Path) -> str | None:
        return path.read_text(encoding="utf-8") if path.exists() else None

    checker = _load_script(
        repo_root / "deploy/images/verify-image-inventory.py", "sn_verify_image_inventory"
    )
    observations: dict[str, dict[str, str]] = {}
    if inventory.exists() and versions.exists():
        parsed_inventory = json.loads(inventory.read_text(encoding="utf-8"))
        checker.require_context(expect_context)
        observations = checker.live_observations(
            parsed_inventory, "speechnexus", expected_context=expect_context
        )
    version_text = read(versions)
    has_workload_pins = version_text is not None and "WORKLOAD_IMAGE_PINS=" in version_text
    compute_pins: dict[str, str] = {}
    if has_workload_pins and version_text is not None:
        parse, _ = _deployment_functions(repo_root)
        # The evaluation reports malformed release pins with the other findings.
        with suppress(KeyError, ValueError):
            _, compute_pins = _workload_image_pins(parse(version_text)["WORKLOAD_IMAGE_PINS"])
    compute_containers = _docker_compute_containers(compute_pins)
    return HostFacts(
        versions_env=version_text,
        compose_env=read(compose_env),
        compute_env=read(compute_env),
        app_pods=_kubectl_pods(),
        app_workloads=_kubectl_workloads() if has_workload_pins else None,
        compute_containers=compute_containers,
        compute_compose_images=_docker_compute_compose_images(compute_containers)
        if compute_containers is not None
        else None,
        inventory=json.loads(inventory.read_text(encoding="utf-8")) if inventory.exists() else None,
        templates=json.loads(templates.read_text(encoding="utf-8")) if templates.exists() else None,
        observations=observations or None,
        expect_context=expect_context,
    )


#: A Pod in one of these phases is finished; its image is history, not the plane.
_TERMINAL_PHASES = ("Succeeded", "Failed")


def _docker_compute_containers(
    pinned_names: Collection[str],
) -> tuple[Mapping[str, str], ...] | None:
    """The compute face's running containers, read from the docker CLI.

    ``image_parity`` compares both faces; recording only the compute *env* would let a
    face that still runs the old tag pass because nothing looked at it.
    """
    import subprocess

    try:
        completed = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"],
            text=True,
            capture_output=True,
            timeout=60,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return None
    rows: list[Mapping[str, str]] = []
    for line in completed.stdout.splitlines():
        names, _, image = line.partition("\t")
        if names not in pinned_names and _repository(image) not in (
            "speechnexus-python",
            "speechnexus-node-controller",
        ):
            continue
        rows.append({"Names": names, "Image": image})
    return tuple(rows) or None


def _docker_compute_compose_images(containers: Sequence[Mapping[str, str]]) -> dict[str, str]:
    """Resolve only the image for each running service using its recorded Compose inputs."""
    import subprocess

    selected = [container["Names"] for container in containers]
    row_format = "{{json .Name}}\t{{json .Config.Labels}}"
    try:
        completed = subprocess.run(
            ["docker", "inspect", "--type", "container", "--format", row_format, *selected],
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return {}

    images: dict[str, str] = {}
    projected: dict[tuple[str, ...], dict[str, str]] = {}
    for row in completed.stdout.splitlines():
        raw_name, _, raw_labels = row.partition("\t")
        try:
            name = json.loads(raw_name).removeprefix("/")
            labels = json.loads(raw_labels) or {}
            prefix = "com.docker.compose."
            cwd = labels[prefix + "project.working_dir"]
            project = labels[prefix + "project"]
            service = labels[prefix + "service"]
            files = labels[prefix + "project.config_files"].split(",")
            env_files = labels.get(prefix + "project.environment_file", "").split(",")
        except KeyError, ValueError:
            continue

        command = ["docker", "compose", "--project-directory", cwd, "--project-name", project]
        for filename in files:
            command.extend(("--file", filename))
        for filename in env_files:
            if filename:
                command.extend(("--env-file", filename))
        key = tuple(command)
        if key not in projected:
            projected[key] = _compose_service_images(command, cwd)
        image = projected[key].get(service)
        if image is not None:
            images[name] = image
    return images


def _compose_service_images(command: list[str], cwd: str) -> dict[str, str]:
    import subprocess

    try:
        completed = subprocess.run(
            [*command, "config", "--format", "json", "--no-env-resolution"],
            cwd=cwd,
            text=True,
            capture_output=True,
            timeout=30,
            check=True,
        )
        services = json.loads(completed.stdout)["services"]
    except OSError, subprocess.SubprocessError, KeyError, ValueError:
        return {}
    return {
        name: spec["image"]
        for name, spec in services.items()
        if isinstance(spec.get("image"), str) and spec["image"]
    }


def _kubectl_pods() -> Mapping[str, Any] | None:
    return _kubectl_objects("pods")


def _kubectl_workloads() -> Mapping[str, Any] | None:
    document = _kubectl_objects("deployments,replicasets,statefulsets,daemonsets,cronjobs,jobs")
    if document is None:
        return None
    return {"items": [_workload_facts(item) for item in document.get("items", ())]}


def _workload_facts(item: Mapping[str, Any]) -> dict[str, Any]:
    metadata = item["metadata"]
    pod_spec = {
        key: [{"name": c["name"], "image": c["image"]} for c in value]
        for key in ("containers", "initContainers")
        if (value := _workload_spec(item).get(key))
    }
    spec: dict[str, Any] = {"template": {"spec": pod_spec}}
    if item["kind"] == "CronJob":
        spec = {"jobTemplate": {"spec": spec}}
    return {
        "kind": item["kind"],
        "metadata": {
            key: metadata[key] for key in ("uid", "name", "ownerReferences") if key in metadata
        },
        "spec": spec,
    }


def _kubectl_objects(resource: str) -> Mapping[str, Any] | None:
    import subprocess

    try:
        completed = subprocess.run(
            ["kubectl", "-n", "speechnexus", "get", resource, "-o", "json"],
            text=True,
            capture_output=True,
            timeout=120,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return None
    try:
        document = json.loads(completed.stdout)
    except ValueError:
        return None
    return document if isinstance(document, dict) else None


# --- connection handling --------------------------------------------------------


def _read_connection(dsn: str, schema: str, *, timeout_seconds: int = 5) -> Any:
    connection = portable_connect(dsn, row_factory=dict_row, connect_timeout=timeout_seconds)
    connection.read_only = True
    cursor = connection.cursor()
    cursor.execute("SELECT set_config('search_path', ?, true)", (schema + ",pg_catalog",))
    return connection


def cast_clock(cursor: Any) -> ClockReader:
    """The cursor already answers ``execute``/``fetchone``; the clock needs only those."""
    clock: ClockReader = cursor
    return clock


def _run_quarantine_and_leases(
    dsn: str, schema: str, *, lease_limit: int
) -> tuple[CheckResult, CheckResult]:
    connection = _read_connection(dsn, schema)
    try:
        with connection.cursor() as cursor:
            now_us = now_us_for(cast_clock(cursor))
            quarantine = check_quarantine(cursor)
            unsettled = check_unsettled_leases(cursor, now_us=now_us, limit=lease_limit)
    finally:
        connection.close()
    return quarantine, unsettled


def _run_abandoned(dsn: str, schema: str) -> CheckResult:
    connection = _read_connection(dsn, schema)
    try:
        with connection.cursor() as cursor:
            return check_abandoned_judgments(cursor)
    finally:
        connection.close()


def _run_generation(dsn: str, schema: str) -> CheckResult:
    rows = generation_agreement_rows(dsn, schema)
    return check_generation_agreement(rows)


# --- the command -----------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="speechnexus-runtime-check",
        description=(
            "Report one verdict per runtime-health check as a single JSON line; "
            "exit non-zero when any evaluated check finds a problem."
        ),
    )
    parser.add_argument("--database-url", default=None, help=f"{RELEASE_DSN_VARIABLE}")
    parser.add_argument("--readiness-database-url", default=None, help=f"{READINESS_DSN_VARIABLE}")
    parser.add_argument("--cancellation-dsn", default=None, help=f"{CANCELLATION_DSN_VARIABLE}")
    parser.add_argument("--engine-health-url", default=None, help=f"{ENGINE_HEALTH_VARIABLE}")
    parser.add_argument(
        "--engine-timeout-seconds", type=float, default=DEFAULT_ENGINE_TIMEOUT_SECONDS
    )
    parser.add_argument("--database-schema", default=DEFAULT_SCHEMA_NAME)
    parser.add_argument("--lease-limit", type=int, default=DEFAULT_LEASE_LIMIT)
    parser.add_argument("--warn-within-seconds", type=int, default=DEFAULT_WARNING_SECONDS)
    parser.add_argument("--host-facts", default=None, help="JSON captured on the operator host")
    parser.add_argument(
        "--capture-host-facts",
        default=None,
        help="read the host facts, write them to this path, then evaluate them",
    )
    parser.add_argument("--repo-root", default=None)
    parser.add_argument("--expect-context", default=None)
    parser.add_argument("--only", default=None, help="comma-separated subset of check names")
    return parser


def _host_facts(path: str | None) -> HostFacts | None:
    if path is None:
        return None
    return HostFacts.from_document(json.loads(Path(path).read_text(encoding="utf-8")))


def _emit(out: TextIO, payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")), file=out, flush=True)


def _evaluate(
    options: argparse.Namespace, *, host_facts: HostFacts | None, repo_root: Path
) -> tuple[list[CheckResult], bool]:
    """Run the requested checks; the flag says whether a dependency was unreadable."""
    wanted = (
        tuple(item.strip() for item in options.only.split(",") if item.strip())
        if options.only
        else CHECK_NAMES
    )
    unknown = sorted({name for name in wanted if name not in CHECK_NAMES})
    if unknown:
        raise ValueError(f"unknown check(s): {', '.join(unknown)}")
    results: list[CheckResult] = []
    unavailable = False

    def add(result: CheckResult) -> None:
        nonlocal unavailable
        if result.status == "unavailable":
            unavailable = True
        results.append(result)

    release_dsn = (options.database_url or os.environ.get(RELEASE_DSN_VARIABLE) or "").strip()
    readiness_dsn = (
        options.readiness_database_url or os.environ.get(READINESS_DSN_VARIABLE) or ""
    ).strip()
    cancellation_dsn = (
        options.cancellation_dsn or os.environ.get(CANCELLATION_DSN_VARIABLE) or ""
    ).strip()

    if "quarantine" in wanted or "unsettled_leases" in wanted:
        if not release_dsn:
            for name in ("quarantine", "unsettled_leases"):
                if name in wanted:
                    add(
                        _verdict(
                            name,
                            (),
                            {"reason": f"this deployment does not set {RELEASE_DSN_VARIABLE}"},
                            status="not_configured",
                        )
                    )
        else:
            try:
                quarantine, unsettled = _run_quarantine_and_leases(
                    release_dsn, options.database_schema, lease_limit=options.lease_limit
                )
            except Exception as error:
                for name in ("quarantine", "unsettled_leases"):
                    if name in wanted:
                        add(
                            _verdict(
                                name, (), {"reason": f"cannot read: {error}"}, status="unavailable"
                            )
                        )
            else:
                for result in (quarantine, unsettled):
                    if result.check in wanted:
                        add(result)

    if "abandoned_judgments" in wanted:
        if not cancellation_dsn:
            add(
                _verdict(
                    "abandoned_judgments",
                    (),
                    {"reason": f"this deployment does not set {CANCELLATION_DSN_VARIABLE}"},
                    status="not_configured",
                )
            )
        else:
            try:
                add(_run_abandoned(cancellation_dsn, options.database_schema))
            except Exception as error:
                add(
                    _verdict(
                        "abandoned_judgments",
                        (),
                        {"reason": f"cannot read: {error}"},
                        status="unavailable",
                    )
                )

    if "generation_agreement" in wanted:
        if not readiness_dsn:
            add(
                _verdict(
                    "generation_agreement",
                    (),
                    {"reason": f"this deployment does not set {READINESS_DSN_VARIABLE}"},
                    status="not_configured",
                )
            )
        else:
            try:
                add(_run_generation(readiness_dsn, options.database_schema))
            except Exception as error:
                add(
                    _verdict(
                        "generation_agreement",
                        (),
                        {"reason": f"cannot read: {error}"},
                        status="unavailable",
                    )
                )

    if "engine_reachability" in wanted:
        add(
            check_engine_reachability(
                (options.engine_health_url or os.environ.get(ENGINE_HEALTH_VARIABLE) or "").strip(),
                timeout_seconds=options.engine_timeout_seconds,
            )
        )

    if "image_parity" in wanted:
        add(check_image_parity(host_facts or HostFacts(), repo_root=repo_root))
    if "live_inventory" in wanted:
        add(check_live_inventory(host_facts or HostFacts(), repo_root=repo_root))
    return results, unavailable


def main(
    argv: Sequence[str] | None = None,
    *,
    out: TextIO | None = None,
    error: TextIO | None = None,
) -> int:
    """Emit the single JSON line, then return the exit code for a supervisor."""
    parser = _parser()
    options = parser.parse_args(list(argv) if argv is not None else None)
    output = out or sys.stdout
    failure = error or sys.stderr
    repo_root = Path(options.repo_root or Path.cwd())
    try:
        if options.capture_host_facts:
            facts = capture_host_facts(repo_root, expect_context=options.expect_context or "")
            Path(options.capture_host_facts).write_text(
                json.dumps(facts.as_document(), indent=2), encoding="utf-8"
            )
        else:
            # ``None`` means "no host facts were offered": the host-only checks say so
            # explicitly instead of pretending the facts were empty.
            facts = _host_facts(options.host_facts) or HostFacts()
        results, unavailable = _evaluate(options, host_facts=facts, repo_root=repo_root)
    except (OSError, ValueError) as error_value:
        print(f"cannot run the check: {error_value}", file=failure)
        return EXIT_USAGE
    problems = [f"{result.check}: {problem}" for result in results for problem in result.problems]
    _emit(
        output,
        {
            "event": EVENT,
            "schema": SCHEMA,
            "problems": problems,
            "checks": [result.as_json() for result in results],
        },
    )
    if problems:
        return EXIT_PROBLEMS
    if unavailable:
        return EXIT_UNAVAILABLE
    return EXIT_CLEAN


if __name__ == "__main__":
    raise SystemExit(main())
