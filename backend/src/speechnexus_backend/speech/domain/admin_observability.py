"""Pure domain types, probe filtering, quantile interpolation, and SLO math.

Zero framework, database, or generated-contract imports belong here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal

PipelineKind = Literal[
    "sync_asr",
    "async_file_asr",
    "sync_tts",
    "voice_craft",
    "realtime_stream",
]
ObservabilityWindow = Literal["1h", "24h", "7d", "30d"]
ZoneId = Literal["edge_ingress", "control_plane", "compute_pool", "state_witness"]
ZoneStatus = Literal["healthy", "degraded", "unready", "unobserved"]
SloDayStatus = Literal["ok", "degraded", "breach", "missing"]
ModelTier = Literal["fast", "quality", "reference"]
ModelTierStatus = Literal["active", "standby", "unqualified"]

PIPELINE_KINDS: tuple[PipelineKind, ...] = (
    "sync_asr",
    "async_file_asr",
    "sync_tts",
    "voice_craft",
    "realtime_stream",
)

MODEL_TIERS: tuple[ModelTier, ...] = ("fast", "quality", "reference")

HISTOGRAM_UPPER_BOUNDS_MS: tuple[int, ...] = (
    50,
    100,
    200,
    350,
    500,
    750,
    1000,
    1500,
    2500,
    5000,
    10000,
    15000,
)

WINDOW_SPECIFICATIONS: Mapping[ObservabilityWindow, tuple[int, int]] = {
    # (window_minutes, timeseries_step_seconds)
    "1h": (60, 60),
    "24h": (24 * 60, 300),
    "7d": (7 * 24 * 60, 3600),
    "30d": (30 * 24 * 60, 6 * 3600),
}

DEFAULT_SLO_TARGET_RATIO = 0.995
SLO_DEGRADED_FLOOR_RATIO = 0.980
SLO_WINDOW_DAYS = 30
USAGE_WINDOW_DAYS = 7

_EXCLUDED_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/healthz",
        "/readyz",
        "/livez",
        "/v1/nexus/version",
        "/v1/nexus/capabilities",
        "/v1/models",
        "/v1/nexus/audit-events",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }
)

_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "/v1/nexus/admin/",
    "/v1/nexus/workspaces",
    "/v1/models/",
    "/docs/",
)


class AdminObservabilityUnavailableError(RuntimeError):
    """Raised when authoritative storage cannot satisfy an observability read."""


class WorkspaceUsageNotFoundError(LookupError):
    """Raised when usage summary is requested for an unknown workspace."""


def classify_business_telemetry_pipeline(method: str, path: str) -> PipelineKind | None:
    """Map an HTTP request to a business telemetry pipeline, or ``None`` to exclude.

    Health probes, version/capability checks, administrative routes, and model
    catalogue lookups are excluded unconditionally so they never dilute real
    business QPM, latency quantiles, or SLO availability windows.
    """
    normalized_method = method.strip().upper()
    normalized_path = path.rstrip("/") or "/"
    if normalized_path in _EXCLUDED_EXACT_PATHS:
        return None
    if any(normalized_path.startswith(prefix) for prefix in _EXCLUDED_PREFIXES):
        return None
    if normalized_method == "POST" and normalized_path == "/v1/audio/transcriptions":
        return "sync_asr"
    if normalized_method == "POST" and normalized_path == "/v1/audio/speech":
        return "sync_tts"
    if normalized_method == "POST" and normalized_path == "/v1/nexus/jobs":
        return "async_file_asr"
    if normalized_method == "POST" and (
        normalized_path == "/v1/nexus/voice-designs"
        or normalized_path == "/v1/nexus/voice-clones"
        or normalized_path.startswith("/v1/nexus/voice-drafts/")
    ):
        return "voice_craft"
    if normalized_path == "/v1/realtime" or (
        normalized_method == "POST" and normalized_path == "/v1/nexus/realtime/sessions"
    ):
        return "realtime_stream"
    return None


def histogram_bucket_index(latency_ms: int) -> int:
    """Return the index into ``HISTOGRAM_UPPER_BOUNDS_MS`` for ``latency_ms``."""
    bounded = max(0, latency_ms)
    for index, upper in enumerate(HISTOGRAM_UPPER_BOUNDS_MS[:-1]):
        if bounded <= upper:
            return index
    return len(HISTOGRAM_UPPER_BOUNDS_MS) - 1


def interpolate_histogram_quantile(counts: Sequence[int], quantile: float) -> int | None:
    """Monotonic piecewise-linear quantile interpolation over the 12 latency buckets.

    Returns ``None`` when the histogram has zero observations.
    """
    if len(counts) != len(HISTOGRAM_UPPER_BOUNDS_MS):
        raise ValueError("Histogram bucket count must match HISTOGRAM_UPPER_BOUNDS_MS")
    if not 0.0 <= quantile <= 1.0:
        raise ValueError("Quantile must be within [0.0, 1.0]")
    total = sum(max(0, count) for count in counts)
    if total <= 0:
        return None
    target = quantile * total
    cumulative = 0
    lower_bound = 0
    for count, upper_bound in zip(counts, HISTOGRAM_UPPER_BOUNDS_MS, strict=True):
        safe_count = max(0, count)
        next_cumulative = cumulative + safe_count
        if safe_count > 0 and next_cumulative >= target:
            fraction = (target - cumulative) / safe_count
            value = lower_bound + fraction * (upper_bound - lower_bound)
            return max(0, round(value))
        cumulative = next_cumulative
        lower_bound = upper_bound
    return HISTOGRAM_UPPER_BOUNDS_MS[-1]


@dataclass(frozen=True, slots=True)
class TelemetryEventSample:
    occurred_at_us: int
    pipeline_kind: PipelineKind
    succeeded: bool
    latency_ms: int
    retried: bool = False
    audio_duration_ms: int = 0
    ttft_ms: int | None = None
    rtf_ppm: int | None = None


@dataclass(frozen=True, slots=True)
class TelemetryMinuteRollupRow:
    bucket_minute: int
    pipeline_kind: PipelineKind
    total_requests: int
    succeeded_requests: int
    failed_requests: int
    retried_requests: int
    audio_duration_ms: int
    latency_sum_ms: int
    ttft_sum_ms: int
    ttft_count: int
    rtf_ppm_sum: int
    rtf_count: int
    histogram_counts: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class SloDailyRow:
    day_key: str
    total_requests: int
    good_requests: int
    breach_requests: int
    observed_minutes: int


@dataclass(frozen=True, slots=True)
class SloDailyWindowFact:
    day: str
    status: SloDayStatus
    availability_ratio: float | None
    total_requests: int


@dataclass(frozen=True, slots=True)
class SloBudgetFact:
    target_ratio: float
    observed_days: int
    remaining_budget_ratio: float | None
    daily_windows: tuple[SloDailyWindowFact, ...]


def compute_slo_budget(
    daily_rows: Mapping[str, SloDailyRow],
    *,
    today_utc: date,
    window_days: int = SLO_WINDOW_DAYS,
    target_ratio: float = DEFAULT_SLO_TARGET_RATIO,
) -> SloBudgetFact:
    """Build a 30-day chronological SLO window list; unobserved days stay ``missing``."""
    windows: list[SloDailyWindowFact] = []
    observed_days = 0
    total_requests = 0
    good_requests = 0
    for offset in range(window_days - 1, -1, -1):
        day_str = (today_utc - timedelta(days=offset)).isoformat()
        row = daily_rows.get(day_str)
        if row is None or row.total_requests <= 0:
            windows.append(
                SloDailyWindowFact(
                    day=day_str,
                    status="missing",
                    availability_ratio=None,
                    total_requests=0,
                )
            )
            continue
        observed_days += 1
        total_requests += row.total_requests
        good_requests += row.good_requests
        ratio = max(0.0, min(1.0, row.good_requests / row.total_requests))
        if ratio >= target_ratio:
            status: SloDayStatus = "ok"
        elif ratio >= SLO_DEGRADED_FLOOR_RATIO:
            status = "degraded"
        else:
            status = "breach"
        windows.append(
            SloDailyWindowFact(
                day=day_str,
                status=status,
                availability_ratio=round(ratio, 6),
                total_requests=row.total_requests,
            )
        )
    if total_requests <= 0:
        remaining_budget_ratio: float | None = None
    else:
        allowed_errors = max(1e-9, (1.0 - target_ratio) * total_requests)
        actual_errors = max(0, total_requests - good_requests)
        remaining = max(0.0, min(1.0, 1.0 - (actual_errors / allowed_errors)))
        remaining_budget_ratio = round(remaining, 6)
    return SloBudgetFact(
        target_ratio=target_ratio,
        observed_days=observed_days,
        remaining_budget_ratio=remaining_budget_ratio,
        daily_windows=tuple(windows),
    )


@dataclass(frozen=True, slots=True)
class HostNodeTopologyRow:
    node_id: str
    node_state: str
    memory_architecture: str
    allocatable_vram_bytes: int
    claimed_vram_bytes: int
    quarantined_vram_bytes: int
    ready_instances: int
    draining_instances: int
    quarantined_instances: int
    active_slots: int
    max_active_slots: int


@dataclass(frozen=True, slots=True)
class TopologyFacts:
    nodes: tuple[HostNodeTopologyRow, ...]
    active_resource_pools: int
    quarantined_leases: int


@dataclass(frozen=True, slots=True)
class ConcurrencySnapshot:
    current_slots: int
    capacity_slots: int


@dataclass(frozen=True, slots=True)
class ModelTierFactRow:
    tier: ModelTier
    binding_ids: tuple[str, ...]
    qualified: bool
    active_instances: int
    active_slots: int
    max_active_slots: int
    declared_vram_bytes: int


@dataclass(frozen=True, slots=True)
class WorkspaceQuotaRow:
    configured: bool
    max_concurrent_attempts: int
    held_slots: int
    quarantined_slots: int
    overflow_policy: Literal["reject_immediately", "queue_with_backoff"]
    policy_revision: str | None


@dataclass(frozen=True, slots=True)
class WorkspaceDailyUsageRow:
    day: str
    asr_jobs: int
    tts_jobs: int
    voice_jobs: int
    succeeded_jobs: int
    failed_jobs: int


@dataclass(frozen=True, slots=True)
class WorkspaceUsageFacts:
    workspace_id: str
    quota: WorkspaceQuotaRow
    daily_rows: Mapping[str, WorkspaceDailyUsageRow]


@dataclass(frozen=True, slots=True)
class JobsFunnelFacts:
    workspace_id: str | None
    queued: int
    running: int
    reconciling_unknown: int
    terminal_24h: int


def utc_iso_timestamp(moment: datetime) -> str:
    """Format a timezone-aware datetime as canonical RFC 3339 UTC timestamp."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("Observability timestamp requires a timezone")
    return moment.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def bytes_to_megabytes(byte_count: int) -> int:
    """Convert non-negative byte counts to integer MiB floor."""
    return max(0, byte_count) // (1024 * 1024)
