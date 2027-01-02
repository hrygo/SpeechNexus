"""Portable SQL readers and writers for admin topology & observability rollups."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, cast

from speechnexus_backend.speech.domain.admin_observability import (
    AdminObservabilityUnavailableError,
    ConcurrencySnapshot,
    HostNodeTopologyRow,
    JobsFunnelFacts,
    ModelTier,
    ModelTierFactRow,
    PipelineKind,
    SloDailyRow,
    TelemetryEventSample,
    TelemetryMinuteRollupRow,
    TopologyFacts,
    WorkspaceDailyUsageRow,
    WorkspaceQuotaRow,
    WorkspaceUsageFacts,
    WorkspaceUsageNotFoundError,
    histogram_bucket_index,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool
from speechnexus_backend.speech.infrastructure.telemetry_rollup_schema import (
    LATENCY_HISTOGRAM_COLUMNS,
)
from speechnexus_portable_sql.vendor import PoolClosed, PoolTimeout, TooManyRequests, psycopg

_TOPOLOGY_NODES_SQL = """
SELECT node.host_node_id,
       node.node_state,
       node.memory_architecture,
       CAST(
           CASE
               WHEN node.allocatable_unified_physical_memory_bytes > 0
                   THEN node.allocatable_unified_physical_memory_bytes
               ELSE node.allocatable_device_memory_bytes
           END AS bigint
       ) AS allocatable_vram_bytes,
       CAST(
           CASE
               WHEN node.allocatable_unified_physical_memory_bytes > 0
                   THEN node.held_unified_physical_memory_bytes
               ELSE node.held_device_memory_bytes
           END AS bigint
       ) AS claimed_vram_bytes,
       CAST(
           CASE
               WHEN node.allocatable_unified_physical_memory_bytes > 0
                   THEN node.quarantined_unified_physical_memory_bytes
               ELSE node.quarantined_device_memory_bytes
           END AS bigint
       ) AS quarantined_vram_bytes,
       CAST(
           COALESCE(SUM(CASE WHEN inst.instance_state = 'ready' THEN 1 ELSE 0 END), 0) AS bigint
       ) AS ready_instances,
       CAST(
           COALESCE(SUM(CASE WHEN inst.instance_state = 'draining' THEN 1 ELSE 0 END), 0) AS bigint
       ) AS draining_instances,
       CAST(
           COALESCE(SUM(CASE WHEN inst.instance_state = 'quarantined' THEN 1 ELSE 0 END), 0)
           AS bigint
       ) AS quarantined_instances,
       CAST(
           COALESCE(
               SUM(CASE WHEN inst.budget_released_at_us IS NULL THEN inst.held_slots ELSE 0 END),
               0
           ) AS bigint
       ) AS active_slots,
       CAST(
           COALESCE(
               SUM(CASE WHEN inst.budget_released_at_us IS NULL THEN inst.max_slots ELSE 0 END),
               0
           ) AS bigint
       ) AS max_active_slots
FROM host_nodes AS node
LEFT JOIN engine_instances AS inst
  ON inst.host_node_id = node.host_node_id
GROUP BY node.host_node_id,
         node.node_state,
         node.memory_architecture,
         node.allocatable_unified_physical_memory_bytes,
         node.allocatable_device_memory_bytes,
         node.held_unified_physical_memory_bytes,
         node.held_device_memory_bytes,
         node.quarantined_unified_physical_memory_bytes,
         node.quarantined_device_memory_bytes
ORDER BY node.host_node_id
"""

_TOPOLOGY_WITNESS_COUNTS_SQL = """
SELECT
    (SELECT CAST(COUNT(*) AS bigint) FROM resource_pools WHERE pool_state = 'active')
        AS active_resource_pools,
    (SELECT CAST(COUNT(*) AS bigint) FROM admission_leases WHERE lease_state = 'quarantined')
        AS quarantined_leases
"""

_LIVE_CONCURRENCY_SQL = """
SELECT
    CAST(COALESCE(SUM(held_slots), 0) AS bigint) AS current_slots,
    CAST(COALESCE(SUM(max_slots), 0) AS bigint) AS capacity_slots
FROM engine_instances
WHERE budget_released_at_us IS NULL
  AND instance_state IN ('ready', 'draining')
"""

_MINUTE_ROLLUPS_SQL = """
SELECT bucket_minute, pipeline_kind, total_requests, succeeded_requests,
       failed_requests, retried_requests, audio_duration_ms, latency_sum_ms,
       ttft_sum_ms, ttft_count, rtf_ppm_sum, rtf_count,
       lat_le_50_ms, lat_le_100_ms, lat_le_200_ms, lat_le_350_ms,
       lat_le_500_ms, lat_le_750_ms, lat_le_1000_ms, lat_le_1500_ms,
       lat_le_2500_ms, lat_le_5000_ms, lat_le_10000_ms, lat_gt_10000_ms
FROM telemetry_minute_rollups
WHERE bucket_minute >= ? AND bucket_minute <= ?
ORDER BY bucket_minute, pipeline_kind
"""

_SLO_DAILY_SQL = """
SELECT day_key, total_requests, good_requests, breach_requests, observed_minutes
FROM slo_daily_windows
WHERE day_key >= ? AND day_key <= ?
ORDER BY day_key
"""

_MODEL_TIER_ROWS_SQL = """
SELECT rev.binding_id,
       rev.release_tier,
       CASE WHEN head.publication_id IS NOT NULL THEN 1 ELSE 0 END AS is_published,
       CAST(
           COALESCE(SUM(CASE WHEN inst.instance_state = 'ready' THEN 1 ELSE 0 END), 0) AS bigint
       ) AS active_instances,
       CAST(
           COALESCE(
               SUM(CASE WHEN inst.budget_released_at_us IS NULL THEN inst.held_slots ELSE 0 END),
               0
           ) AS bigint
       ) AS active_slots,
       CAST(
           COALESCE(
               SUM(CASE WHEN inst.budget_released_at_us IS NULL THEN inst.max_slots ELSE 0 END),
               0
           ) AS bigint
       ) AS max_active_slots,
       CAST(
           COALESCE(
               SUM(
                   CASE
                       WHEN inst.budget_released_at_us IS NULL THEN
                           CASE
                               WHEN inst.peak_unified_physical_memory_bytes > 0
                                   THEN inst.peak_unified_physical_memory_bytes
                               ELSE inst.peak_device_memory_bytes
                           END
                       ELSE 0
                   END
               ),
               0
           ) AS bigint
       ) AS declared_vram_bytes
FROM speech_binding_revisions AS rev
LEFT JOIN speech_publications AS pub
  ON pub.binding_revision_id = rev.revision_id
LEFT JOIN speech_publication_heads AS head
  ON head.publication_id = pub.publication_id
LEFT JOIN engine_instances AS inst
  ON inst.binding_revision_id = rev.revision_id
GROUP BY rev.binding_id, rev.release_tier, head.publication_id
ORDER BY rev.release_tier, rev.binding_id
"""

_WORKSPACE_EXISTS_SQL = "SELECT workspace_id FROM speech_workspaces WHERE workspace_id = ?"

_WORKSPACE_QUOTA_SQL = """
SELECT max_attempts, held_attempts, quarantined_attempts, policy_revision
FROM workspace_quotas
WHERE workspace_id = ?
"""

_WORKSPACE_JOBS_WINDOW_SQL = """
SELECT kind, state, created_at_us
FROM speech_jobs
WHERE workspace_id = ?
  AND created_at_us >= ?
  AND created_at_us < ?
"""

_JOBS_FUNNEL_ALL_SQL = """
SELECT
    CAST(COALESCE(SUM(CASE WHEN state = 'pending' THEN 1 ELSE 0 END), 0) AS bigint) AS queued,
    CAST(COALESCE(SUM(CASE WHEN state = 'running' THEN 1 ELSE 0 END), 0) AS bigint) AS running,
    CAST(COALESCE(SUM(CASE WHEN state = 'cancelling' THEN 1 ELSE 0 END), 0) AS bigint)
        AS cancelling_jobs,
    CAST(
        COALESCE(
            SUM(
                CASE
                    WHEN state IN ('succeeded', 'failed', 'cancelled', 'expired')
                     AND updated_at_us >= ?
                    THEN 1
                    ELSE 0
                END
            ),
            0
        ) AS bigint
    ) AS terminal_24h
FROM speech_jobs
"""

_JOBS_FUNNEL_WORKSPACE_SQL = """
SELECT
    CAST(COALESCE(SUM(CASE WHEN state = 'pending' THEN 1 ELSE 0 END), 0) AS bigint) AS queued,
    CAST(COALESCE(SUM(CASE WHEN state = 'running' THEN 1 ELSE 0 END), 0) AS bigint) AS running,
    CAST(COALESCE(SUM(CASE WHEN state = 'cancelling' THEN 1 ELSE 0 END), 0) AS bigint)
        AS cancelling_jobs,
    CAST(
        COALESCE(
            SUM(
                CASE
                    WHEN state IN ('succeeded', 'failed', 'cancelled', 'expired')
                     AND updated_at_us >= ?
                    THEN 1
                    ELSE 0
                END
            ),
            0
        ) AS bigint
    ) AS terminal_24h
FROM speech_jobs
WHERE workspace_id = ?
"""

_QUARANTINED_LEASES_SQL = (
    "SELECT CAST(COUNT(*) AS bigint) AS quarantined_leases "
    "FROM admission_leases WHERE lease_state = 'quarantined'"
)

_LOCK_MINUTE_ROLLUP_SQL = """
SELECT bucket_minute
FROM telemetry_minute_rollups
WHERE bucket_minute = ? AND pipeline_kind = ?
FOR UPDATE
"""

_INSERT_MINUTE_ROLLUP_SQL = """
INSERT INTO telemetry_minute_rollups (
    bucket_minute, pipeline_kind, total_requests, succeeded_requests,
    failed_requests, retried_requests, audio_duration_ms, latency_sum_ms,
    ttft_sum_ms, ttft_count, rtf_ppm_sum, rtf_count,
    lat_le_50_ms, lat_le_100_ms, lat_le_200_ms, lat_le_350_ms,
    lat_le_500_ms, lat_le_750_ms, lat_le_1000_ms, lat_le_1500_ms,
    lat_le_2500_ms, lat_le_5000_ms, lat_le_10000_ms, lat_gt_10000_ms
) VALUES (
    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
)
"""

_UPDATE_MINUTE_ROLLUP_SQL = """
UPDATE telemetry_minute_rollups
SET total_requests = total_requests + 1,
    succeeded_requests = succeeded_requests + ?,
    failed_requests = failed_requests + ?,
    retried_requests = retried_requests + ?,
    audio_duration_ms = audio_duration_ms + ?,
    latency_sum_ms = latency_sum_ms + ?,
    ttft_sum_ms = ttft_sum_ms + ?,
    ttft_count = ttft_count + ?,
    rtf_ppm_sum = rtf_ppm_sum + ?,
    rtf_count = rtf_count + ?,
    lat_le_50_ms = lat_le_50_ms + ?,
    lat_le_100_ms = lat_le_100_ms + ?,
    lat_le_200_ms = lat_le_200_ms + ?,
    lat_le_350_ms = lat_le_350_ms + ?,
    lat_le_500_ms = lat_le_500_ms + ?,
    lat_le_750_ms = lat_le_750_ms + ?,
    lat_le_1000_ms = lat_le_1000_ms + ?,
    lat_le_1500_ms = lat_le_1500_ms + ?,
    lat_le_2500_ms = lat_le_2500_ms + ?,
    lat_le_5000_ms = lat_le_5000_ms + ?,
    lat_le_10000_ms = lat_le_10000_ms + ?,
    lat_gt_10000_ms = lat_gt_10000_ms + ?
WHERE bucket_minute = ? AND pipeline_kind = ?
"""

_LOCK_SLO_DAILY_SQL = """
SELECT observed_minutes
FROM slo_daily_windows
WHERE day_key = ?
FOR UPDATE
"""

_INSERT_SLO_DAILY_SQL = """
INSERT INTO slo_daily_windows (
    day_key, total_requests, good_requests, breach_requests, observed_minutes, updated_at_us
) VALUES (?, ?, ?, ?, ?, ?)
"""

_UPDATE_SLO_DAILY_SQL = """
UPDATE slo_daily_windows
SET total_requests = total_requests + 1,
    good_requests = good_requests + ?,
    breach_requests = breach_requests + ?,
    observed_minutes = ?,
    updated_at_us = ?
WHERE day_key = ?
"""

ALL_PORTABLE_STATEMENTS: tuple[str, ...] = (
    _TOPOLOGY_NODES_SQL,
    _TOPOLOGY_WITNESS_COUNTS_SQL,
    _LIVE_CONCURRENCY_SQL,
    _MINUTE_ROLLUPS_SQL,
    _SLO_DAILY_SQL,
    _MODEL_TIER_ROWS_SQL,
    _WORKSPACE_EXISTS_SQL,
    _WORKSPACE_QUOTA_SQL,
    _WORKSPACE_JOBS_WINDOW_SQL,
    _JOBS_FUNNEL_ALL_SQL,
    _JOBS_FUNNEL_WORKSPACE_SQL,
    _QUARANTINED_LEASES_SQL,
    _LOCK_MINUTE_ROLLUP_SQL,
    _INSERT_MINUTE_ROLLUP_SQL,
    _UPDATE_MINUTE_ROLLUP_SQL,
    _LOCK_SLO_DAILY_SQL,
    _INSERT_SLO_DAILY_SQL,
    _UPDATE_SLO_DAILY_SQL,
)


class PostgresAdminObservabilityReads:
    """Bounded read-only projection for administrative observability."""

    def __init__(self, pool: SpeechPool, *, timeout_seconds: float = 3.0) -> None:
        self._pool = pool
        self._timeout_seconds = timeout_seconds

    def _run_read(self, callback: Any) -> Any:
        deadline = time.monotonic() + self._timeout_seconds
        try:
            with (
                self._pool.connection(timeout=self._timeout_seconds) as connection,
                connection.transaction(),
            ):
                if time.monotonic() >= deadline:
                    raise AdminObservabilityUnavailableError("Observability read deadline exceeded")
                result = callback(connection)
                if time.monotonic() >= deadline:
                    raise AdminObservabilityUnavailableError("Observability read deadline exceeded")
                return result
        except WorkspaceUsageNotFoundError:
            raise
        except (
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            RuntimeError,
            KeyError,
            TypeError,
            ValueError,
        ) as error:
            raise AdminObservabilityUnavailableError("Observability read unavailable") from error

    def read_topology(self) -> TopologyFacts:
        def _query(connection: Any) -> TopologyFacts:
            node_rows = connection.execute(_TOPOLOGY_NODES_SQL).fetchall()
            witness_row = connection.execute(_TOPOLOGY_WITNESS_COUNTS_SQL).fetchone()
            nodes = tuple(
                HostNodeTopologyRow(
                    node_id=str(row["host_node_id"]),
                    node_state=str(row["node_state"]),
                    memory_architecture=str(row["memory_architecture"]),
                    allocatable_vram_bytes=int(row["allocatable_vram_bytes"]),
                    claimed_vram_bytes=int(row["claimed_vram_bytes"]),
                    quarantined_vram_bytes=int(row["quarantined_vram_bytes"]),
                    ready_instances=int(row["ready_instances"]),
                    draining_instances=int(row["draining_instances"]),
                    quarantined_instances=int(row["quarantined_instances"]),
                    active_slots=int(row["active_slots"]),
                    max_active_slots=int(row["max_active_slots"]),
                )
                for row in node_rows
            )
            return TopologyFacts(
                nodes=nodes,
                active_resource_pools=(
                    int(witness_row["active_resource_pools"]) if witness_row is not None else 0
                ),
                quarantined_leases=(
                    int(witness_row["quarantined_leases"]) if witness_row is not None else 0
                ),
            )

        return cast(TopologyFacts, self._run_read(_query))

    def read_live_concurrency(self) -> ConcurrencySnapshot:
        def _query(connection: Any) -> ConcurrencySnapshot:
            row = connection.execute(_LIVE_CONCURRENCY_SQL).fetchone()
            if row is None:
                return ConcurrencySnapshot(current_slots=0, capacity_slots=0)
            return ConcurrencySnapshot(
                current_slots=int(row["current_slots"]),
                capacity_slots=int(row["capacity_slots"]),
            )

        return cast(ConcurrencySnapshot, self._run_read(_query))

    def read_minute_rollups(
        self, *, start_bucket_minute: int, end_bucket_minute: int
    ) -> tuple[TelemetryMinuteRollupRow, ...]:
        def _query(connection: Any) -> tuple[TelemetryMinuteRollupRow, ...]:
            rows = connection.execute(
                _MINUTE_ROLLUPS_SQL, (start_bucket_minute, end_bucket_minute)
            ).fetchall()
            result: list[TelemetryMinuteRollupRow] = []
            for row in rows:
                hist = tuple(int(row[col]) for col in LATENCY_HISTOGRAM_COLUMNS)
                result.append(
                    TelemetryMinuteRollupRow(
                        bucket_minute=int(row["bucket_minute"]),
                        pipeline_kind=cast(PipelineKind, str(row["pipeline_kind"])),
                        total_requests=int(row["total_requests"]),
                        succeeded_requests=int(row["succeeded_requests"]),
                        failed_requests=int(row["failed_requests"]),
                        retried_requests=int(row["retried_requests"]),
                        audio_duration_ms=int(row["audio_duration_ms"]),
                        latency_sum_ms=int(row["latency_sum_ms"]),
                        ttft_sum_ms=int(row["ttft_sum_ms"]),
                        ttft_count=int(row["ttft_count"]),
                        rtf_ppm_sum=int(row["rtf_ppm_sum"]),
                        rtf_count=int(row["rtf_count"]),
                        histogram_counts=hist,
                    )
                )
            return tuple(result)

        return cast(tuple[TelemetryMinuteRollupRow, ...], self._run_read(_query))

    def read_slo_daily_windows(
        self, *, start_day_key: str, end_day_key: str
    ) -> dict[str, SloDailyRow]:
        def _query(connection: Any) -> dict[str, SloDailyRow]:
            rows = connection.execute(_SLO_DAILY_SQL, (start_day_key, end_day_key)).fetchall()
            return {
                str(row["day_key"]): SloDailyRow(
                    day_key=str(row["day_key"]),
                    total_requests=int(row["total_requests"]),
                    good_requests=int(row["good_requests"]),
                    breach_requests=int(row["breach_requests"]),
                    observed_minutes=int(row["observed_minutes"]),
                )
                for row in rows
            }

        return cast(dict[str, SloDailyRow], self._run_read(_query))

    def read_model_tier_combos(self) -> tuple[ModelTierFactRow, ...]:
        def _query(connection: Any) -> tuple[ModelTierFactRow, ...]:
            rows = connection.execute(_MODEL_TIER_ROWS_SQL).fetchall()
            grouped: dict[ModelTier, list[dict[str, Any]]] = {}
            for row in rows:
                raw_tier = str(row["release_tier"])
                if raw_tier not in ("fast", "quality", "reference"):
                    continue
                tier = cast(ModelTier, raw_tier)
                grouped.setdefault(tier, []).append(row)
            result: list[ModelTierFactRow] = []
            for tier, items in grouped.items():
                binding_ids = tuple(sorted({str(item["binding_id"]) for item in items}))
                qualified = any(int(item["is_published"]) > 0 for item in items)
                result.append(
                    ModelTierFactRow(
                        tier=tier,
                        binding_ids=binding_ids,
                        qualified=qualified,
                        active_instances=sum(int(item["active_instances"]) for item in items),
                        active_slots=sum(int(item["active_slots"]) for item in items),
                        max_active_slots=sum(int(item["max_active_slots"]) for item in items),
                        declared_vram_bytes=sum(int(item["declared_vram_bytes"]) for item in items),
                    )
                )
            return tuple(result)

        return cast(tuple[ModelTierFactRow, ...], self._run_read(_query))

    def read_workspace_usage(
        self, *, workspace_id: str, start_time_us: int, end_time_us: int
    ) -> WorkspaceUsageFacts:
        def _query(connection: Any) -> WorkspaceUsageFacts:
            exists = connection.execute(_WORKSPACE_EXISTS_SQL, (workspace_id,)).fetchone()
            if exists is None:
                raise WorkspaceUsageNotFoundError(workspace_id)
            quota_row = connection.execute(_WORKSPACE_QUOTA_SQL, (workspace_id,)).fetchone()
            if quota_row is None:
                quota = WorkspaceQuotaRow(
                    configured=False,
                    max_concurrent_attempts=0,
                    held_slots=0,
                    quarantined_slots=0,
                    overflow_policy="reject_immediately",
                    policy_revision=None,
                )
            else:
                quota = WorkspaceQuotaRow(
                    configured=True,
                    max_concurrent_attempts=int(quota_row["max_attempts"]),
                    held_slots=int(quota_row["held_attempts"]),
                    quarantined_slots=int(quota_row["quarantined_attempts"]),
                    overflow_policy="reject_immediately",
                    policy_revision=str(quota_row["policy_revision"]),
                )
            job_rows = connection.execute(
                _WORKSPACE_JOBS_WINDOW_SQL, (workspace_id, start_time_us, end_time_us)
            ).fetchall()
            counters: dict[str, list[int]] = {}
            for row in job_rows:
                day_str = (
                    datetime.fromtimestamp(int(row["created_at_us"]) / 1_000_000, tz=UTC)
                    .date()
                    .isoformat()
                )
                bucket = counters.setdefault(day_str, [0, 0, 0, 0, 0])
                kind = str(row["kind"])
                if kind == "asr":
                    bucket[0] += 1
                elif kind == "tts":
                    bucket[1] += 1
                else:
                    bucket[2] += 1
                state = str(row["state"])
                if state == "succeeded":
                    bucket[3] += 1
                elif state == "failed":
                    bucket[4] += 1
            daily_rows = {
                day_str: WorkspaceDailyUsageRow(
                    day=day_str,
                    asr_jobs=vals[0],
                    tts_jobs=vals[1],
                    voice_jobs=vals[2],
                    succeeded_jobs=vals[3],
                    failed_jobs=vals[4],
                )
                for day_str, vals in counters.items()
            }
            return WorkspaceUsageFacts(
                workspace_id=workspace_id,
                quota=quota,
                daily_rows=daily_rows,
            )

        return cast(WorkspaceUsageFacts, self._run_read(_query))

    def read_jobs_funnel(
        self, *, workspace_id: str | None, terminal_since_us: int
    ) -> JobsFunnelFacts:
        def _query(connection: Any) -> JobsFunnelFacts:
            if workspace_id is None:
                row = connection.execute(_JOBS_FUNNEL_ALL_SQL, (terminal_since_us,)).fetchone()
                quarantined_row = connection.execute(_QUARANTINED_LEASES_SQL).fetchone()
                quarantined_leases = (
                    int(quarantined_row["quarantined_leases"]) if quarantined_row is not None else 0
                )
            else:
                row = connection.execute(
                    _JOBS_FUNNEL_WORKSPACE_SQL, (terminal_since_us, workspace_id)
                ).fetchone()
                quarantined_leases = 0
            queued = int(row["queued"]) if row is not None else 0
            running = int(row["running"]) if row is not None else 0
            cancelling = int(row["cancelling_jobs"]) if row is not None else 0
            terminal_24h = int(row["terminal_24h"]) if row is not None else 0
            return JobsFunnelFacts(
                workspace_id=workspace_id,
                queued=queued,
                running=running,
                reconciling_unknown=cancelling + quarantined_leases,
                terminal_24h=terminal_24h,
            )

        return cast(JobsFunnelFacts, self._run_read(_query))


class PostgresTelemetryRollupWriter:
    """Portable read-modify-write accumulator for telemetry rollups and SLO windows."""

    def __init__(self, pool: SpeechPool, *, timeout_seconds: float = 1.5) -> None:
        self._pool = pool
        self._timeout_seconds = timeout_seconds

    def record_sample(self, sample: TelemetryEventSample) -> None:
        bucket_minute = max(0, sample.occurred_at_us // 60_000_000)
        day_key = (
            datetime.fromtimestamp(sample.occurred_at_us / 1_000_000, tz=UTC).date().isoformat()
        )
        bucket_idx = histogram_bucket_index(sample.latency_ms)
        hist_values = tuple(
            1 if idx == bucket_idx else 0 for idx in range(len(LATENCY_HISTOGRAM_COLUMNS))
        )
        succeeded_inc = 1 if sample.succeeded else 0
        failed_inc = 0 if sample.succeeded else 1
        retried_inc = 1 if sample.retried else 0
        ttft_sum_inc = max(0, sample.ttft_ms) if sample.ttft_ms is not None else 0
        ttft_cnt_inc = 1 if sample.ttft_ms is not None else 0
        rtf_sum_inc = max(0, sample.rtf_ppm) if sample.rtf_ppm is not None else 0
        rtf_cnt_inc = 1 if sample.rtf_ppm is not None else 0
        latency_inc = max(0, sample.latency_ms)
        audio_inc = max(0, sample.audio_duration_ms)

        try:
            with (
                self._pool.connection(timeout=self._timeout_seconds) as connection,
                connection.transaction(),
            ):
                minute_exists = connection.execute(
                    _LOCK_MINUTE_ROLLUP_SQL, (bucket_minute, sample.pipeline_kind)
                ).fetchone()
                if minute_exists is None:
                    connection.execute(
                        _INSERT_MINUTE_ROLLUP_SQL,
                        (
                            bucket_minute,
                            sample.pipeline_kind,
                            1,
                            succeeded_inc,
                            failed_inc,
                            retried_inc,
                            audio_inc,
                            latency_inc,
                            ttft_sum_inc,
                            ttft_cnt_inc,
                            rtf_sum_inc,
                            rtf_cnt_inc,
                            *hist_values,
                        ),
                    )
                else:
                    connection.execute(
                        _UPDATE_MINUTE_ROLLUP_SQL,
                        (
                            succeeded_inc,
                            failed_inc,
                            retried_inc,
                            audio_inc,
                            latency_inc,
                            ttft_sum_inc,
                            ttft_cnt_inc,
                            rtf_sum_inc,
                            rtf_cnt_inc,
                            *hist_values,
                            bucket_minute,
                            sample.pipeline_kind,
                        ),
                    )

                day_exists = connection.execute(_LOCK_SLO_DAILY_SQL, (day_key,)).fetchone()
                if day_exists is None:
                    connection.execute(
                        _INSERT_SLO_DAILY_SQL,
                        (
                            day_key,
                            1,
                            succeeded_inc,
                            failed_inc,
                            1,
                            sample.occurred_at_us,
                        ),
                    )
                else:
                    next_observed = min(
                        1440,
                        int(day_exists["observed_minutes"]) + (1 if minute_exists is None else 0),
                    )
                    connection.execute(
                        _UPDATE_SLO_DAILY_SQL,
                        (
                            succeeded_inc,
                            failed_inc,
                            next_observed,
                            sample.occurred_at_us,
                            day_key,
                        ),
                    )
        except (
            psycopg.Error,
            PoolClosed,
            PoolTimeout,
            TooManyRequests,
            RuntimeError,
            KeyError,
            TypeError,
            ValueError,
        ):
            # Telemetry rollup persistence is best-effort and must never fail a
            # settled speech business response.
            return
