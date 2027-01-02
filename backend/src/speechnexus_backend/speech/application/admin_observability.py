"""Application orchestration for administrative topology, observability, and funnel reads."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Protocol

from speechnexus_backend.speech.application.readiness import ProbeStatus, ReadinessReport
from speechnexus_backend.speech.domain.admin_observability import (
    HISTOGRAM_UPPER_BOUNDS_MS,
    MODEL_TIERS,
    PIPELINE_KINDS,
    SLO_WINDOW_DAYS,
    USAGE_WINDOW_DAYS,
    WINDOW_SPECIFICATIONS,
    ConcurrencySnapshot,
    JobsFunnelFacts,
    ModelTierFactRow,
    ModelTierStatus,
    ObservabilityWindow,
    PipelineKind,
    SloDailyRow,
    TelemetryEventSample,
    TelemetryMinuteRollupRow,
    TopologyFacts,
    WorkspaceDailyUsageRow,
    WorkspaceUsageFacts,
    ZoneStatus,
    bytes_to_megabytes,
    compute_slo_budget,
    interpolate_histogram_quantile,
    utc_iso_timestamp,
)


class AdminObservabilityReads(Protocol):
    def read_topology(self) -> TopologyFacts: ...

    def read_live_concurrency(self) -> ConcurrencySnapshot: ...

    def read_minute_rollups(
        self, *, start_bucket_minute: int, end_bucket_minute: int
    ) -> tuple[TelemetryMinuteRollupRow, ...]: ...

    def read_slo_daily_windows(
        self, *, start_day_key: str, end_day_key: str
    ) -> dict[str, SloDailyRow]: ...

    def read_model_tier_combos(self) -> tuple[ModelTierFactRow, ...]: ...

    def read_workspace_usage(
        self, *, workspace_id: str, start_time_us: int, end_time_us: int
    ) -> WorkspaceUsageFacts: ...

    def read_jobs_funnel(
        self, *, workspace_id: str | None, terminal_since_us: int
    ) -> JobsFunnelFacts: ...


class TelemetryRollupSink(Protocol):
    def record_sample(self, sample: TelemetryEventSample) -> None: ...


class NullTelemetryRollupSink:
    """No-op telemetry sink when multiplexed/standalone writer is not configured."""

    def record_sample(self, sample: TelemetryEventSample) -> None:
        return None


def _probe_ok(report: ReadinessReport | None, fragment: str) -> bool:
    if report is None:
        return False
    for check in report.checks:
        if fragment in check.name.lower():
            return check.status is ProbeStatus.OK
    return report.ready


def _zone_status_from_counts(active: int, total: int) -> ZoneStatus:
    if total <= 0:
        return "unobserved"
    if active >= total:
        return "healthy"
    if active > 0:
        return "degraded"
    return "unready"


class AdminObservabilityService:
    """Read-only assembly for admin topology, golden signals, tiers, usage, and funnel."""

    def __init__(self, reads: AdminObservabilityReads) -> None:
        self._reads = reads

    def topology(
        self,
        *,
        readiness_report: ReadinessReport | None,
        now: datetime,
    ) -> dict[str, object]:
        facts = self._reads.read_topology()
        db_ok = _probe_ok(readiness_report, "sql") or _probe_ok(readiness_report, "database")
        obj_ok = _probe_ok(readiness_report, "object") or _probe_ok(readiness_report, "storage")
        if readiness_report is not None and not readiness_report.checks:
            db_ok = readiness_report.ready
            obj_ok = readiness_report.ready

        ready_nodes = sum(1 for node in facts.nodes if node.node_state == "ready")
        total_nodes = len(facts.nodes)
        compute_status = _zone_status_from_counts(ready_nodes, total_nodes)
        witness_active = int(db_ok) + int(obj_ok)
        witness_status: ZoneStatus = (
            "healthy" if witness_active == 2 else "degraded" if witness_active == 1 else "unready"
        )
        control_status: ZoneStatus = (
            "healthy" if (readiness_report is None or readiness_report.ready) else "degraded"
        )
        zones = [
            {
                "zone_id": "edge_ingress",
                "label": "接入网关",
                "status": "healthy" if control_status == "healthy" else "degraded",
                "active_units": 1,
                "total_units": 1,
                "detail": "speech-api edge active",
            },
            {
                "zone_id": "control_plane",
                "label": "控制与业务面",
                "status": control_status,
                "active_units": 1 if control_status == "healthy" else 0,
                "total_units": 1,
                "detail": "ready" if control_status == "healthy" else "readiness degraded",
            },
            {
                "zone_id": "compute_pool",
                "label": "受管计算节点池",
                "status": compute_status,
                "active_units": ready_nodes,
                "total_units": total_nodes,
                "detail": f"{ready_nodes}/{total_nodes} ready nodes",
            },
            {
                "zone_id": "state_witness",
                "label": "权威状态与存储见证",
                "status": witness_status,
                "active_units": witness_active,
                "total_units": 2,
                "detail": (
                    f"db={'ok' if db_ok else 'failed'}, storage={'ok' if obj_ok else 'failed'}"
                ),
            },
        ]
        nodes = [
            {
                "node_id": node.node_id,
                "node_state": node.node_state,
                "memory_architecture": node.memory_architecture,
                "allocatable_vram_mb": bytes_to_megabytes(node.allocatable_vram_bytes),
                "claimed_vram_mb": bytes_to_megabytes(node.claimed_vram_bytes),
                "quarantined_vram_mb": bytes_to_megabytes(node.quarantined_vram_bytes),
                "observed_vram_mb": None,
                "gpu_temp_celsius": None,
                "telemetry_source": "declared_only",
                "ready_instances": node.ready_instances,
                "draining_instances": node.draining_instances,
                "quarantined_instances": node.quarantined_instances,
                "active_slots": node.active_slots,
                "max_active_slots": node.max_active_slots,
            }
            for node in facts.nodes
        ]
        return {
            "object": "nexus.admin.topology",
            "generated_at": utc_iso_timestamp(now),
            "zones": zones,
            "nodes": nodes,
            "storage_witness": {
                "database_status": "ok" if db_ok else "failed",
                "object_storage_status": "ok" if obj_ok else "failed",
                "active_resource_pools": facts.active_resource_pools,
                "quarantined_leases": facts.quarantined_leases,
            },
        }

    def observability_summary(
        self,
        *,
        window: ObservabilityWindow,
        now: datetime,
    ) -> dict[str, object]:
        window_minutes, _ = WINDOW_SPECIFICATIONS[window]
        utc_now = now.astimezone(UTC)
        end_minute = int(utc_now.timestamp()) // 60
        start_minute = max(0, end_minute - window_minutes + 1)

        concurrency = self._reads.read_live_concurrency()
        rollups = self._reads.read_minute_rollups(
            start_bucket_minute=start_minute,
            end_bucket_minute=end_minute,
        )

        today_utc: date = utc_now.date()
        slo_start_day = (today_utc - timedelta(days=SLO_WINDOW_DAYS - 1)).isoformat()
        slo_rows = self._reads.read_slo_daily_windows(
            start_day_key=slo_start_day,
            end_day_key=today_utc.isoformat(),
        )
        slo_budget = compute_slo_budget(slo_rows, today_utc=today_utc)

        bucket_len = len(HISTOGRAM_UPPER_BOUNDS_MS)
        by_pipeline_totals: dict[PipelineKind, list[int]] = {
            kind: [0, 0, 0] for kind in PIPELINE_KINDS
        }
        by_pipeline_hist: dict[PipelineKind, list[int]] = {
            kind: [0] * bucket_len for kind in PIPELINE_KINDS
        }

        total_requests = 0
        succeeded_requests = 0
        retried_count = 0
        observed_minutes: set[int] = set()
        asr_rtf_values: list[float] = []
        tts_ttft_values: list[int] = []

        for row in rollups:
            observed_minutes.add(row.bucket_minute)
            total_requests += row.total_requests
            succeeded_requests += row.succeeded_requests
            retried_count += row.retried_requests

            totals = by_pipeline_totals[row.pipeline_kind]
            totals[0] += row.total_requests
            totals[1] += row.succeeded_requests
            totals[2] += row.failed_requests

            hist = by_pipeline_hist[row.pipeline_kind]
            for idx, count in enumerate(row.histogram_counts):
                hist[idx] += count

            if row.pipeline_kind in ("sync_asr", "async_file_asr") and row.rtf_count > 0:
                asr_rtf_values.append((row.rtf_ppm_sum / row.rtf_count) / 1_000_000.0)
            if row.pipeline_kind == "sync_tts" and row.ttft_count > 0:
                tts_ttft_values.append(round(row.ttft_sum_ms / row.ttft_count))

        business_qpm: float | None = (
            round(total_requests / max(1, len(observed_minutes)), 3)
            if total_requests > 0 and observed_minutes
            else None
        )
        business_success_rate: float | None = (
            round(max(0.0, min(1.0, succeeded_requests / total_requests)), 6)
            if total_requests > 0
            else None
        )

        asr_p50, asr_p95 = _series_p50_p95_float(asr_rtf_values)
        tts_p50, tts_p95 = _series_p50_p95_int(tts_ttft_values)

        pipeline_latencies = [
            {
                "pipeline_kind": kind,
                "total_requests": by_pipeline_totals[kind][0],
                "succeeded_requests": by_pipeline_totals[kind][1],
                "failed_requests": by_pipeline_totals[kind][2],
                "p50_ms": interpolate_histogram_quantile(by_pipeline_hist[kind], 0.50),
                "p95_ms": interpolate_histogram_quantile(by_pipeline_hist[kind], 0.95),
                "p99_ms": interpolate_histogram_quantile(by_pipeline_hist[kind], 0.99),
            }
            for kind in PIPELINE_KINDS
        ]

        return {
            "object": "nexus.admin.observability_summary",
            "window": window,
            "generated_at": utc_iso_timestamp(utc_now),
            "golden_signals": {
                "active_concurrency_slots": {
                    "current": concurrency.current_slots,
                    "capacity": concurrency.capacity_slots,
                },
                "business_qpm": business_qpm,
                "asr_rtf": {"p50": asr_p50, "p95": asr_p95},
                "tts_ttft_ms": {"p50": tts_p50, "p95": tts_p95},
                "business_success_rate": business_success_rate,
                "retried_or_healed_count": retried_count,
            },
            "pipeline_latencies": pipeline_latencies,
            "slo_budget": {
                "target_ratio": slo_budget.target_ratio,
                "observed_days": slo_budget.observed_days,
                "remaining_budget_ratio": slo_budget.remaining_budget_ratio,
                "daily_windows": [
                    {
                        "day": item.day,
                        "status": item.status,
                        "availability_ratio": item.availability_ratio,
                        "total_requests": item.total_requests,
                    }
                    for item in slo_budget.daily_windows
                ],
            },
        }

    def observability_timeseries(
        self,
        *,
        window: ObservabilityWindow,
        now: datetime,
    ) -> dict[str, object]:
        window_minutes, step_seconds = WINDOW_SPECIFICATIONS[window]
        step_minutes = max(1, step_seconds // 60)
        utc_now = now.astimezone(UTC)
        end_minute = int(utc_now.timestamp()) // 60
        start_minute = max(0, end_minute - window_minutes + 1)

        rollups = self._reads.read_minute_rollups(
            start_bucket_minute=start_minute,
            end_bucket_minute=end_minute,
        )

        bucket_len = len(HISTOGRAM_UPPER_BOUNDS_MS)
        grouped: dict[int, tuple[int, int, int, list[int]]] = {}
        for row in rollups:
            slot_minute = (row.bucket_minute // step_minutes) * step_minutes
            prev = grouped.get(slot_minute)
            if prev is None:
                hist = list(row.histogram_counts)
                grouped[slot_minute] = (
                    row.total_requests,
                    row.succeeded_requests,
                    row.failed_requests,
                    hist,
                )
            else:
                tot, suc, fail, hist = prev
                for idx in range(bucket_len):
                    hist[idx] += row.histogram_counts[idx]
                grouped[slot_minute] = (
                    tot + row.total_requests,
                    suc + row.succeeded_requests,
                    fail + row.failed_requests,
                    hist,
                )

        points = []
        for slot_minute in sorted(grouped):
            tot, suc, fail, hist = grouped[slot_minute]
            ts = datetime.fromtimestamp(slot_minute * 60, tz=UTC)
            points.append(
                {
                    "timestamp": utc_iso_timestamp(ts),
                    "total_requests": tot,
                    "succeeded_requests": suc,
                    "failed_requests": fail,
                    "p50_ms": interpolate_histogram_quantile(hist, 0.50),
                    "p95_ms": interpolate_histogram_quantile(hist, 0.95),
                }
            )

        return {
            "object": "nexus.admin.observability_timeseries",
            "window": window,
            "step_seconds": step_seconds,
            "generated_at": utc_iso_timestamp(utc_now),
            "points": points,
        }

    def model_tier_combos(self) -> dict[str, object]:
        rows_by_tier = {row.tier: row for row in self._reads.read_model_tier_combos()}
        data: list[dict[str, object]] = []
        for tier in MODEL_TIERS:
            row = rows_by_tier.get(tier)
            if row is None:
                data.append(
                    {
                        "tier": tier,
                        "status": "unqualified",
                        "qualified": False,
                        "binding_ids": [],
                        "active_instances": 0,
                        "active_slots": 0,
                        "max_active_slots": 0,
                        "declared_vram_mb": 0,
                    }
                )
                continue
            status: ModelTierStatus
            if not row.qualified:
                status = "unqualified"
            elif row.active_instances > 0:
                status = "active"
            else:
                status = "standby"
            data.append(
                {
                    "tier": tier,
                    "status": status,
                    "qualified": row.qualified,
                    "binding_ids": list(row.binding_ids),
                    "active_instances": row.active_instances,
                    "active_slots": row.active_slots,
                    "max_active_slots": row.max_active_slots,
                    "declared_vram_mb": bytes_to_megabytes(row.declared_vram_bytes),
                }
            )
        return {"object": "nexus.list", "data": data}

    def workspace_usage_summary(
        self,
        *,
        workspace_id: str,
        now: datetime,
    ) -> dict[str, object]:
        utc_now = now.astimezone(UTC)
        today_utc = utc_now.date()
        start_day = today_utc - timedelta(days=USAGE_WINDOW_DAYS - 1)
        start_dt = datetime(start_day.year, start_day.month, start_day.day, tzinfo=UTC)
        end_dt = datetime(today_utc.year, today_utc.month, today_utc.day, tzinfo=UTC) + timedelta(
            days=1
        )
        facts: WorkspaceUsageFacts = self._reads.read_workspace_usage(
            workspace_id=workspace_id,
            start_time_us=int(start_dt.timestamp() * 1_000_000),
            end_time_us=int(end_dt.timestamp() * 1_000_000),
        )
        daily_usage = []
        for offset in range(USAGE_WINDOW_DAYS - 1, -1, -1):
            day_str = (today_utc - timedelta(days=offset)).isoformat()
            row: WorkspaceDailyUsageRow | None = facts.daily_rows.get(day_str)
            daily_usage.append(
                {
                    "day": day_str,
                    "asr_jobs": row.asr_jobs if row is not None else 0,
                    "tts_jobs": row.tts_jobs if row is not None else 0,
                    "voice_jobs": row.voice_jobs if row is not None else 0,
                    "succeeded_jobs": row.succeeded_jobs if row is not None else 0,
                    "failed_jobs": row.failed_jobs if row is not None else 0,
                }
            )
        return {
            "object": "nexus.workspace_usage_summary",
            "workspace_id": facts.workspace_id,
            "generated_at": utc_iso_timestamp(utc_now),
            "quota": {
                "configured": facts.quota.configured,
                "max_concurrent_attempts": facts.quota.max_concurrent_attempts,
                "held_slots": facts.quota.held_slots,
                "quarantined_slots": facts.quota.quarantined_slots,
                "overflow_policy": facts.quota.overflow_policy,
                "policy_revision": facts.quota.policy_revision,
            },
            "daily_usage_7d": daily_usage,
        }

    def jobs_funnel(
        self,
        *,
        workspace_id: str | None,
        now: datetime,
    ) -> dict[str, object]:
        utc_now = now.astimezone(UTC)
        since_us = int((utc_now - timedelta(hours=24)).timestamp() * 1_000_000)
        facts = self._reads.read_jobs_funnel(
            workspace_id=workspace_id,
            terminal_since_us=since_us,
        )
        return {
            "object": "nexus.admin.jobs_funnel",
            "workspace_id": facts.workspace_id,
            "generated_at": utc_iso_timestamp(utc_now),
            "queued": facts.queued,
            "running": facts.running,
            "reconciling_unknown": facts.reconciling_unknown,
            "terminal_24h": facts.terminal_24h,
        }


def _series_p50_p95_float(values: list[float]) -> tuple[float | None, float | None]:
    if not values:
        return None, None
    ordered = sorted(values)
    p50 = ordered[(len(ordered) - 1) * 50 // 100]
    p95 = ordered[(len(ordered) - 1) * 95 // 100]
    return round(p50, 4), round(p95, 4)


def _series_p50_p95_int(values: list[int]) -> tuple[int | None, int | None]:
    if not values:
        return None, None
    ordered = sorted(values)
    p50 = ordered[(len(ordered) - 1) * 50 // 100]
    p95 = ordered[(len(ordered) - 1) * 95 // 100]
    return p50, p95
