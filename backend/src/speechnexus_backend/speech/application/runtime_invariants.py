"""Shared pure runtime health invariants, controller-head consultation, and engine probe evidence.

Extracted under WS-2 S3.3a so long-running ``workers/`` (such as ``reconciler_worker``)
and offline ``ops/`` CLIs (``runtime_check``, ``controller_head``, ``engine_readiness``,
``engine_registration``) share one authoritative definition without ``workers -> ops``
imports or ``speech.application -> speech.infrastructure`` violations.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from speechnexus_backend.speech.domain.quarantine_visibility import QuarantinedLease
from speechnexus_backend.speech.domain.runtime_intents import RuntimeBinding

CONTROLLER_URL_VARIABLE: Final = "SPEECHNEXUS_CONTROLLER_API_URL"
CONTROLLER_TOKEN_VARIABLE: Final = "SPEECHNEXUS_CONTROLLER_API_TOKEN"
ENGINE_HEALTH_VARIABLE: Final = "SPEECHNEXUS_ENGINE_HEALTH_URL"
DEFAULT_ENGINE_TIMEOUT_SECONDS: Final = 5.0

#: The repair command both this module's messages and the operations doc point at.
ADOPTION_COMMAND: Final = "speechnexus-adopt-generation"

ADOPTION_ALIGNED: Final = "aligned"
ADOPTION_ADOPTABLE: Final = "adoptable"
ADOPTION_REFUSED: Final = "refused"

PREVIOUS_STOPPED: Final = "node_reported_stopped"
PREVIOUS_VOIDED: Final = "node_voided_prepare"
PREVIOUS_STOP_MISSING: Final = "missing"
PREVIOUS_STOP_EVIDENCE_KINDS: Final = (
    PREVIOUS_STOPPED,
    PREVIOUS_VOIDED,
    PREVIOUS_STOP_MISSING,
)

_STOP_EVIDENCE_WORDS: Final = {
    PREVIOUS_STOPPED: "stopped",
    PREVIOUS_VOIDED: "a prepare it never ran",
    PREVIOUS_STOP_MISSING: "gone with no recorded stop evidence",
}

_MAX_HEAD_BYTES: Final = 65_536
_MAX_PROBE_BYTES: Final = 65_536
_HEAD_PATH: Final = "/internal/v1/nodes/{node_id}/instances/{instance_id}/head"

EXIT_INVALID: Final = 2
EXIT_CONFLICT: Final = 4
EXIT_UNAVAILABLE: Final = 5

type Row = dict[str, Any]


class ControllerConsultationError(Exception):
    """The controller could not answer, so no generation fact was obtained."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class NodeInstanceHead:
    """The lifecycle head the node derived for one instance."""

    instance_id: str
    current_generation: int | None
    generation_high_water: int | None
    stopped_generations: tuple[int, ...] = ()
    voided_generations: tuple[int, ...] = ()
    last_fencing_token: int | None = None


@dataclass(frozen=True, slots=True)
class GenerationAdoptionDecision:
    """Whether the ledger may adopt the node's generation, and on what evidence."""

    outcome: str
    ledger_generation: int
    adopted_generation: int | None = None
    previous_stop_evidence: str | None = None
    code: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ControllerEndpoint:
    url: str
    token: str


def configured_endpoint(env: Mapping[str, str]) -> ControllerEndpoint | None:
    """Read the controller endpoint, or ``None`` when the deployment has none."""
    url = env.get(CONTROLLER_URL_VARIABLE, "").strip()
    token = env.get(CONTROLLER_TOKEN_VARIABLE, "").strip()
    if not url and not token:
        return None
    if not url or not token:
        raise ControllerConsultationError(
            "controller_not_configured",
            f"set both {CONTROLLER_URL_VARIABLE} and {CONTROLLER_TOKEN_VARIABLE}, or neither",
        )
    parsed = urlsplit(url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ControllerConsultationError(
            "invalid_controller_url",
            f"{CONTROLLER_URL_VARIABLE} must be an http(s) origin without credentials",
        )
    return ControllerEndpoint(url.rstrip("/"), token)


def _generations(document: Mapping[str, object], name: str) -> tuple[int, ...]:
    value = document.get(name)
    if value is None:
        return ()
    if not isinstance(value, list) or any(type(item) is not int or item < 1 for item in value):
        raise ControllerConsultationError(
            "controller_head_invalid", f"{name} is not a list of positive integers"
        )
    return tuple(sorted(set(value)))


def read_head(
    endpoint: ControllerEndpoint,
    *,
    node_id: str,
    instance_id: str,
    timeout_seconds: float = 5.0,
) -> NodeInstanceHead:
    """Read one instance's derived head from its node controller."""
    if not 0 < timeout_seconds <= 30:
        raise ControllerConsultationError(
            "invalid_controller_timeout", "controller timeout is out of range"
        )
    path = _HEAD_PATH.format(
        node_id=quote(node_id, safe=""), instance_id=quote(instance_id, safe="")
    )
    request = Request(
        endpoint.url + path,
        headers={"Authorization": f"Bearer {endpoint.token}", "Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            status = int(response.status)
            body = response.read(_MAX_HEAD_BYTES + 1)
    except HTTPError as error:
        raise ControllerConsultationError(
            "controller_refused",
            f"the controller answered {error.code} for the head of {instance_id} on {node_id}",
        ) from None
    except URLError, TimeoutError, OSError:
        raise ControllerConsultationError(
            "controller_unreachable",
            f"the controller at {endpoint.url} is unreachable from this host",
        ) from None
    if status != 200:
        raise ControllerConsultationError(
            "controller_refused",
            f"the controller answered {status} for the head of {instance_id} on {node_id}",
        )
    if len(body) > _MAX_HEAD_BYTES:
        raise ControllerConsultationError(
            "controller_head_too_large", "the head response exceeds the bounded size"
        )
    try:
        document = json.loads(body)
    except ValueError:
        raise ControllerConsultationError(
            "controller_head_invalid", "the head response is not JSON"
        ) from None
    if not isinstance(document, dict):
        raise ControllerConsultationError(
            "controller_head_invalid", "the head response is not a JSON object"
        )
    current = document.get("current_generation")
    high_water = document.get("generation_high_water")
    for name, value in (("current_generation", current), ("generation_high_water", high_water)):
        if value is not None and (type(value) is not int or value < 1):
            raise ControllerConsultationError(
                "controller_head_invalid", f"{name} is not a positive integer or null"
            )
    fencing_token = document.get("last_fencing_token")
    if fencing_token is not None and (type(fencing_token) is not int or fencing_token < 0):
        raise ControllerConsultationError(
            "controller_head_invalid", "last_fencing_token is not a non-negative integer or null"
        )
    return NodeInstanceHead(
        instance_id=str(document.get("instance_id", instance_id)),
        current_generation=current,
        generation_high_water=high_water,
        stopped_generations=_generations(document, "stopped_generations"),
        voided_generations=_generations(document, "voided_generations"),
        last_fencing_token=fencing_token,
    )


def generation_disagreement(
    ledger_generation: int, head: NodeInstanceHead, *, node_id: str
) -> str | None:
    """Why the ledger's generation and the node's disagree, or ``None`` when they agree."""
    if head.current_generation is None:
        return None
    if head.current_generation == ledger_generation:
        return None
    return (
        f"instance {head.instance_id} is registered at generation {ledger_generation} in the "
        f"coordination ledger, but node {node_id} has prepared generation "
        f"{head.current_generation} (high water {head.generation_high_water}); a receipt "
        f"signed for generation {ledger_generation} would attest an instance that node does "
        "not serve. The ledger cannot simply be restated at generation "
        f"{head.current_generation}: that answers `previous_generation_active`, because the "
        f"ledger still holds generation {ledger_generation} as unreleased (#1282 live). "
        "Converge one of the two ways: roll the node forward (stop generation "
        f"{head.current_generation}, prepare the next one, register it — this restarts the "
        "engine) and the ledger follows, or adopt the node's generation in the ledger with "
        f"{ADOPTION_COMMAND} --instance {head.instance_id} --node {node_id} --engine-url <url>, "
        "an audited repair that retires the intervening generations. Until one is done, "
        "admission gets no usable receipt for this instance"
    )


def decide_generation_adoption(
    ledger_generation: int,
    head: NodeInstanceHead,
    *,
    node_id: str,
    accept_missing_stop_evidence: bool = False,
) -> GenerationAdoptionDecision:
    """The one place that decides whether the ledger may adopt the node's generation."""
    if head.current_generation is None:
        return GenerationAdoptionDecision(
            ADOPTION_REFUSED,
            ledger_generation,
            code="node_has_no_intent",
            reason=(
                f"node {node_id} holds no runtime intent for {head.instance_id}, so there is "
                "no generation to adopt; register the instance where it actually runs"
            ),
        )
    adopted = head.current_generation
    if adopted == ledger_generation:
        return GenerationAdoptionDecision(
            ADOPTION_ALIGNED,
            ledger_generation,
            reason=(
                f"the ledger and node {node_id} already agree on generation {ledger_generation}; "
                "nothing to adopt"
            ),
        )
    if adopted < ledger_generation:
        return GenerationAdoptionDecision(
            ADOPTION_REFUSED,
            ledger_generation,
            code="ledger_ahead_of_node",
            reason=(
                f"the ledger is at generation {ledger_generation} but node {node_id} prepared "
                f"only generation {adopted}; adoption moves the ledger forward to what the node "
                "serves and never back, so this divergence is not repaired here -- prepare the "
                "ledger's generation on the node instead"
            ),
        )
    if head.generation_high_water is None or head.generation_high_water < adopted:
        return GenerationAdoptionDecision(
            ADOPTION_REFUSED,
            ledger_generation,
            code="node_head_incomplete",
            reason=(
                f"node {node_id} reports generation {adopted} as current but a high water of "
                f"{head.generation_high_water}; the head contradicts itself, so its testimony "
                "cannot be cited"
            ),
        )
    if not head.last_fencing_token:
        return GenerationAdoptionDecision(
            ADOPTION_REFUSED,
            ledger_generation,
            code="node_head_incomplete",
            reason=(
                f"node {node_id} did not report a usable fencing token for generation "
                f"{adopted} (got {head.last_fencing_token}); the adopted generation's receipt "
                "must carry the token the node serves, and an invented token would attest an "
                "epoch nobody holds"
            ),
        )
    if ledger_generation in head.stopped_generations:
        evidence = PREVIOUS_STOPPED
    elif ledger_generation in head.voided_generations:
        evidence = PREVIOUS_VOIDED
    elif accept_missing_stop_evidence:
        evidence = PREVIOUS_STOP_MISSING
    else:
        return GenerationAdoptionDecision(
            ADOPTION_REFUSED,
            ledger_generation,
            code="previous_generation_stop_unconfirmed",
            reason=(
                f"node {node_id} reports generation {adopted} as current but says nothing about "
                f"generation {ledger_generation}: it is not in stopped_generations "
                f"{list(head.stopped_generations)} or voided_generations "
                f"{list(head.voided_generations)}. Adopting it would retire a generation without "
                "evidence that it stopped serving. If the intervening generations are known to be "
                "gone (for example an operator stop nobody recorded in the ledger), pass "
                "--accept-missing-stop-evidence: the audit row then records `missing`, which is "
                "the weaker claim it actually is"
            ),
        )
    return GenerationAdoptionDecision(
        ADOPTION_ADOPTABLE,
        ledger_generation,
        adopted_generation=adopted,
        previous_stop_evidence=evidence,
        code=None,
        reason=(
            f"node {node_id} serves generation {adopted} at fencing token "
            f"{head.last_fencing_token} and reports generation {ledger_generation} as "
            f"{_STOP_EVIDENCE_WORDS[evidence]}; the ledger can adopt generation {adopted}"
        ),
    )


class RegistrationError(Exception):
    """Stable operator-facing failure; the transaction is always rolled back."""

    def __init__(self, code: str, message: str, exit_code: int = EXIT_CONFLICT) -> None:
        self.code = code
        self.message = message
        self.exit_code = exit_code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class EngineProbe:
    url: str
    status: int
    content_type: str
    body_sha256: str
    body_bytes: int
    observed_at_us: int


def _probe_url(engine_url: str) -> str:
    parsed = urlsplit(engine_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise RegistrationError(
            "invalid_engine_url",
            "engine URL must be an http(s) origin without credentials",
            EXIT_INVALID,
        )
    path = parsed.path or "/"
    if path == "/":
        path = "/health"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


def probe_engine(
    engine_url: str,
    *,
    timeout_seconds: float = 5.0,
    opener: Callable[..., Any] | None = None,
) -> EngineProbe:
    """Probe the operator-supplied engine health endpoint; never retry silently."""
    if not 0 < timeout_seconds <= 30:
        raise RegistrationError(
            "invalid_health_timeout", "health timeout is out of range", EXIT_INVALID
        )
    url = _probe_url(engine_url)
    request = Request(url, headers={"Accept": "application/json, text/plain;q=0.9"})
    open_fn = urlopen if opener is None else opener
    try:
        with open_fn(request, timeout=timeout_seconds) as response:
            status = int(response.status)
            body = response.read(_MAX_PROBE_BYTES + 1)
            content_type = response.headers.get("Content-Type", "")
    except HTTPError as error:
        raise RegistrationError(
            "engine_unhealthy",
            f"health endpoint returned HTTP {error.code}",
            EXIT_UNAVAILABLE,
        ) from None
    except URLError, TimeoutError, OSError:
        raise RegistrationError(
            "engine_unreachable",
            "health endpoint is unreachable from this operator host",
            EXIT_UNAVAILABLE,
        ) from None
    if status != 200:
        raise RegistrationError(
            "engine_unhealthy",
            f"health endpoint returned HTTP {status}",
            EXIT_UNAVAILABLE,
        )
    if len(body) > _MAX_PROBE_BYTES:
        raise RegistrationError(
            "engine_health_too_large",
            "health response exceeds the bounded probe size",
            EXIT_UNAVAILABLE,
        )
    return EngineProbe(
        url=url,
        status=status,
        content_type=content_type[:128],
        body_sha256="sha256:" + hashlib.sha256(body).hexdigest(),
        body_bytes=len(body),
        observed_at_us=time.time_ns() // 1_000,
    )


def probe_evidence_document(
    *,
    kind: str,
    instance_id: str,
    instance_generation: int,
    binding: RuntimeBinding,
    probe: EngineProbe,
    model_id: str | None,
) -> tuple[str, Row]:
    """The bounded evidence document one health probe is recorded as."""
    document: Row = {
        "kind": kind,
        "model_id": model_id,
        "instance_id": instance_id,
        "instance_generation": instance_generation,
        "target_node_id": binding.target_node_id,
        "pool_id": binding.pool_id,
        "gateway_id": binding.gateway_id,
        "probe_url": probe.url,
        "http_status": probe.status,
        "content_type": probe.content_type,
        "body_sha256": probe.body_sha256,
        "body_bytes": probe.body_bytes,
        "observed_at_us": probe.observed_at_us,
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest(), document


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
            "status": self.check_status,
            "problems": list(self.problems),
            "facts": dict(self.facts),
        }

    @property
    def check_status(self) -> str:
        return self.status


def verdict(
    check: str, problems: Sequence[str], facts: Mapping[str, Any], *, status: str | None = None
) -> CheckResult:
    resolved = status or ("problem" if problems else "ok")
    return CheckResult(check=check, status=resolved, problems=tuple(problems), facts=dict(facts))


LeaseReader = Callable[[Any], tuple[QuarantinedLease, ...]]
AttemptCounter = Callable[[Any], int]
EligibleReader = Callable[..., tuple[dict[str, Any], ...]]
AbandonedReader = Callable[[Any], tuple[dict[str, Any], ...]]


def evaluate_quarantine(
    cursor: Any,
    *,
    read_leases: LeaseReader,
    count_attempts: AttemptCounter,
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
    return verdict(
        "quarantine",
        problems,
        {
            "quarantined_leases": len(leases),
            "quarantined_slots": sum(lease.reserved_slots for lease in leases),
            "quarantined_attempts": attempts,
        },
    )


def evaluate_unsettled_leases(
    cursor: Any,
    *,
    now_us: int,
    limit: int,
    read_candidates: EligibleReader,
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
    return verdict(
        "unsettled_leases",
        problems,
        {
            "eligible": len(rows),
            "limit": limit,
            "reserved_slots": sum(int(row["reserved_slots"]) for row in rows),
            "truncated": len(rows) >= limit,
        },
    )


def evaluate_abandoned_judgments(
    cursor: Any,
    *,
    read_ledger: AbandonedReader,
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
    return verdict(
        "abandoned_judgments",
        problems,
        {
            "exhausted": len(rows),
            "latest_judged_at_us": max(instants) if instants else None,
            "missing_judged_at_us": len(missing),
            "adoption_command": ADOPTION_COMMAND,
        },
    )


def _http_health_status(url: str, timeout_seconds: float) -> int:
    request = Request(url, method="GET")
    try:
        with urlopen(request, timeout=timeout_seconds) as answer:
            return int(answer.status)
    except HTTPError as error:
        return int(error.code)


def check_engine_reachability(
    url: str,
    *,
    timeout_seconds: float = DEFAULT_ENGINE_TIMEOUT_SECONDS,
    opener: Callable[[str, float], int] | None = None,
) -> CheckResult:
    """The file-ASR engine answers its own health URL from this network position."""
    if not url:
        return verdict(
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
        return verdict(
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
        return verdict(
            "engine_reachability",
            (f"the engine at {url} answered HTTP {status_code}, not 200",),
            facts,
        )
    return verdict("engine_reachability", (), facts)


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
    return verdict(
        "generation_agreement",
        problems,
        {"ready_instances": len(rows), "disagreements": len(problems)},
    )
