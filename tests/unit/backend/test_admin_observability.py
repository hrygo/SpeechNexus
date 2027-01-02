"""Unit and ASGI boundary tests for admin topology, observability rollups, and funnel routes."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from speechnexus_contracts import ContractValidationError
from speechnexus_contracts.admin import parse

from speechnexus_backend.composition.app import create_app
from speechnexus_backend.runtimes.settings import Settings
from speechnexus_backend.speech.application.admin_observability import (
    AdminObservabilityService,
)
from speechnexus_backend.speech.application.readiness import (
    ProbeStatus,
    ReadinessService,
)
from speechnexus_backend.speech.domain.admin_observability import (
    HISTOGRAM_UPPER_BOUNDS_MS,
    ConcurrencySnapshot,
    HostNodeTopologyRow,
    JobsFunnelFacts,
    ModelTierFactRow,
    SloDailyRow,
    TelemetryEventSample,
    TelemetryMinuteRollupRow,
    TopologyFacts,
    WorkspaceDailyUsageRow,
    WorkspaceQuotaRow,
    WorkspaceUsageFacts,
    WorkspaceUsageNotFoundError,
    classify_business_telemetry_pipeline,
    compute_slo_budget,
    histogram_bucket_index,
    interpolate_histogram_quantile,
)
from speechnexus_backend.speech.infrastructure.admin_observability_postgres import (
    ALL_PORTABLE_STATEMENTS,
    PostgresAdminObservabilityReads,
    PostgresTelemetryRollupWriter,
)
from speechnexus_backend.speech.infrastructure.telemetry_rollup_schema import (
    ADMIN_OBSERVABILITY_READABLE_TABLES,
    LATENCY_HISTOGRAM_COLUMNS,
    SLO_DAILY_WINDOW_UPDATE_COLUMNS,
    SLO_DAILY_WINDOWS_TABLE,
    TELEMETRY_MINUTE_ROLLUP_UPDATE_COLUMNS,
    TELEMETRY_MINUTE_ROLLUPS_TABLE,
)
from speechnexus_portable_sql.subset import placeholder_count
from speechnexus_portable_sql.subset import validate as validate_portable_sql


class _StubProbe:
    def __init__(self, probe_name: str, status: ProbeStatus, detail: str | None = None) -> None:
        self._name = probe_name
        self._status = status
        self._detail = detail

    @property
    def name(self) -> str:
        return self._name

    async def check(self) -> str | None:
        if self._status is not ProbeStatus.OK:
            raise RuntimeError(self._detail or "probe failed")
        return self._detail


class _FakeReads:
    def __init__(
        self,
        *,
        rollups: tuple[TelemetryMinuteRollupRow, ...] = (),
        slo_rows: dict[str, SloDailyRow] | None = None,
        known_workspaces: set[str] | None = None,
    ) -> None:
        self._rollups = rollups
        self._slo_rows = slo_rows or {}
        self._known_workspaces = (
            known_workspaces if known_workspaces is not None else {"workspace-default"}
        )

    def read_topology(self) -> TopologyFacts:
        return TopologyFacts(
            nodes=(
                HostNodeTopologyRow(
                    node_id="node-gpu-01",
                    node_state="ready",
                    memory_architecture="unified",
                    allocatable_vram_bytes=64 * 1024 * 1024 * 1024,
                    claimed_vram_bytes=16 * 1024 * 1024 * 1024,
                    quarantined_vram_bytes=0,
                    ready_instances=2,
                    draining_instances=0,
                    quarantined_instances=0,
                    active_slots=3,
                    max_active_slots=12,
                ),
            ),
            active_resource_pools=2,
            quarantined_leases=1,
        )

    def read_live_concurrency(self) -> ConcurrencySnapshot:
        return ConcurrencySnapshot(current_slots=3, capacity_slots=12)

    def read_minute_rollups(
        self, *, start_bucket_minute: int, end_bucket_minute: int
    ) -> tuple[TelemetryMinuteRollupRow, ...]:
        return tuple(
            row
            for row in self._rollups
            if start_bucket_minute <= row.bucket_minute <= end_bucket_minute
        )

    def read_slo_daily_windows(
        self, *, start_day_key: str, end_day_key: str
    ) -> dict[str, SloDailyRow]:
        return {
            key: value
            for key, value in self._slo_rows.items()
            if start_day_key <= key <= end_day_key
        }

    def read_model_tier_combos(self) -> tuple[ModelTierFactRow, ...]:
        return (
            ModelTierFactRow(
                tier="fast",
                binding_ids=("binding-asr-fast", "binding-tts-fast"),
                qualified=True,
                active_instances=2,
                active_slots=3,
                max_active_slots=12,
                declared_vram_bytes=16 * 1024 * 1024 * 1024,
            ),
            ModelTierFactRow(
                tier="quality",
                binding_ids=("binding-asr-quality",),
                qualified=True,
                active_instances=0,
                active_slots=0,
                max_active_slots=0,
                declared_vram_bytes=0,
            ),
        )

    def read_workspace_usage(
        self, *, workspace_id: str, start_time_us: int, end_time_us: int
    ) -> WorkspaceUsageFacts:
        if workspace_id not in self._known_workspaces:
            raise WorkspaceUsageNotFoundError(workspace_id)
        today = datetime.now(UTC).date().isoformat()
        return WorkspaceUsageFacts(
            workspace_id=workspace_id,
            quota=WorkspaceQuotaRow(
                configured=True,
                max_concurrent_attempts=16,
                held_slots=2,
                quarantined_slots=0,
                overflow_policy="reject_immediately",
                policy_revision="3",
            ),
            daily_rows={
                today: WorkspaceDailyUsageRow(
                    day=today,
                    asr_jobs=5,
                    tts_jobs=3,
                    voice_jobs=1,
                    succeeded_jobs=8,
                    failed_jobs=1,
                )
            },
        )

    def read_jobs_funnel(
        self, *, workspace_id: str | None, terminal_since_us: int
    ) -> JobsFunnelFacts:
        return JobsFunnelFacts(
            workspace_id=workspace_id,
            queued=4,
            running=2,
            reconciling_unknown=1,
            terminal_24h=27,
        )


class _RecordingSink:
    def __init__(self) -> None:
        self.samples: list[TelemetryEventSample] = []

    def record_sample(self, sample: TelemetryEventSample) -> None:
        self.samples.append(sample)


def _test_settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        database_url="postgresql://127.0.0.1:1/speechnexus-test",
        object_storage_endpoint="http://127.0.0.1:1",
        object_storage_healthcheck_url="http://127.0.0.1:1/health",
        object_storage_bucket="speechnexus-test",
        asset_allowed_hosts=("testserver",),
    )


def _ready_service() -> ReadinessService:
    return ReadinessService(
        [
            _StubProbe("postgresql", ProbeStatus.OK, "connected"),
            _StubProbe("object_storage", ProbeStatus.OK, "reachable"),
        ],
        timeout_seconds=1.0,
    )


def test_probe_traffic_never_pollutes_business_rollups() -> None:
    """Red-test 1: health, version, and admin probes must produce 0 telemetry samples."""
    sink = _RecordingSink()
    service = AdminObservabilityService(_FakeReads())
    app = create_app(
        settings=_test_settings(),
        readiness=_ready_service(),
        admin_observability=service,
        telemetry_sink=sink,
    )
    client = TestClient(app)

    for path in (
        "/healthz",
        "/readyz",
        "/v1/nexus/version",
        "/v1/nexus/admin/topology",
        "/v1/nexus/admin/observability/summary",
        "/v1/nexus/admin/observability/timeseries",
        "/v1/nexus/admin/model-tier-combos",
        "/v1/nexus/admin/jobs/funnel",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)

    # 405 method refusals on business paths must also never enter rollups.
    wrong_method = client.get("/v1/audio/speech")
    assert wrong_method.status_code == 405
    assert sink.samples == []

    # Empty rollups must report honest None / missing instead of synthetic defaults.
    summary = client.get("/v1/nexus/admin/observability/summary").json()
    assert summary["golden_signals"]["business_qpm"] is None
    assert summary["golden_signals"]["business_success_rate"] is None
    assert summary["slo_budget"]["remaining_budget_ratio"] is None
    assert summary["slo_budget"]["observed_days"] == 0
    assert len(summary["slo_budget"]["daily_windows"]) == 30
    assert all(
        day["status"] == "missing" and day["availability_ratio"] is None
        for day in summary["slo_budget"]["daily_windows"]
    )

    # Classifier direct check: probes excluded, business POST endpoints included.
    assert classify_business_telemetry_pipeline("GET", "/healthz") is None
    assert classify_business_telemetry_pipeline("GET", "/readyz") is None
    assert classify_business_telemetry_pipeline("GET", "/v1/nexus/version") is None
    assert classify_business_telemetry_pipeline("GET", "/v1/nexus/admin/topology") is None
    assert classify_business_telemetry_pipeline("POST", "/v1/audio/transcriptions") == "sync_asr"
    assert classify_business_telemetry_pipeline("POST", "/v1/audio/speech") == "sync_tts"
    assert classify_business_telemetry_pipeline("POST", "/v1/nexus/jobs") == "async_file_asr"
    assert classify_business_telemetry_pipeline("POST", "/v1/nexus/voice-designs") == "voice_craft"
    assert (
        classify_business_telemetry_pipeline("POST", "/v1/nexus/realtime/sessions")
        == "realtime_stream"
    )

    # Real business POST (even when returning 503 because speech engine is unconfigured)
    # IS classified and recorded as a failed business attempt.
    speech_resp = client.post("/v1/audio/speech", json={"model": "m", "input": "hi", "voice": "v"})
    assert speech_resp.status_code == 503
    assert len(sink.samples) == 1
    assert sink.samples[0].pipeline_kind == "sync_tts"
    assert sink.samples[0].succeeded is False


def test_sparse_slo_windows_and_monotonic_histogram_quantiles() -> None:
    """Red-test 2: missing days never fabricate 100%, and quantiles stay monotonic."""
    today = date(2027, 1, 2)
    slo = compute_slo_budget(
        {
            "2027-01-02": SloDailyRow("2027-01-02", 1000, 998, 2, 120),
            "2027-01-01": SloDailyRow("2027-01-01", 500, 480, 20, 60),
        },
        today_utc=today,
    )
    assert slo.observed_days == 2
    assert len(slo.daily_windows) == 30
    missing_days = [item for item in slo.daily_windows if item.status == "missing"]
    assert len(missing_days) == 28
    assert all(
        item.availability_ratio is None and item.total_requests == 0 for item in missing_days
    )
    assert slo.daily_windows[-1].status == "ok"
    assert slo.daily_windows[-2].status == "breach"

    # Contract-level red guard: fabricating availability_ratio=1.0 on a missing day must fail.
    with pytest.raises(ContractValidationError):
        parse(
            "SloDailyWindow",
            {
                "day": "2026-12-10",
                "status": "missing",
                "availability_ratio": 1.0,
                "total_requests": 0,
            },
        )

    # Empty histogram returns None; populated histogram stays monotonic p50 <= p95 <= p99.
    empty = (0,) * len(HISTOGRAM_UPPER_BOUNDS_MS)
    assert interpolate_histogram_quantile(empty, 0.50) is None
    counts = [0] * len(HISTOGRAM_UPPER_BOUNDS_MS)
    counts[histogram_bucket_index(120)] = 60
    counts[histogram_bucket_index(420)] = 30
    counts[histogram_bucket_index(1800)] = 10
    p50 = interpolate_histogram_quantile(counts, 0.50)
    p95 = interpolate_histogram_quantile(counts, 0.95)
    p99 = interpolate_histogram_quantile(counts, 0.99)
    assert p50 is not None and p95 is not None and p99 is not None
    assert p50 <= p95 <= p99


def test_six_admin_observability_routes_and_error_envelopes() -> None:
    """Red-test 3: verify 200 shapes, 400 invalid inputs, 404, 405 envelope, and 503."""
    now_minute = int(datetime.now(UTC).timestamp()) // 60
    hist = [0] * len(HISTOGRAM_UPPER_BOUNDS_MS)
    hist[histogram_bucket_index(180)] = 10
    rollup = TelemetryMinuteRollupRow(
        bucket_minute=now_minute,
        pipeline_kind="sync_asr",
        total_requests=10,
        succeeded_requests=10,
        failed_requests=0,
        retried_requests=1,
        audio_duration_ms=20_000,
        latency_sum_ms=1800,
        ttft_sum_ms=0,
        ttft_count=0,
        rtf_ppm_sum=900_000,
        rtf_count=10,
        histogram_counts=tuple(hist),
    )
    app = create_app(
        settings=_test_settings(),
        readiness=_ready_service(),
        admin_observability=AdminObservabilityService(_FakeReads(rollups=(rollup,))),
    )
    client = TestClient(app)

    topology = client.get("/v1/nexus/admin/topology")
    assert topology.status_code == 200
    body = topology.json()
    assert body["object"] == "nexus.admin.topology"
    assert len(body["zones"]) == 4
    assert body["storage_witness"]["database_status"] == "ok"
    assert body["storage_witness"]["object_storage_status"] == "ok"
    assert body["nodes"][0]["telemetry_source"] == "declared_only"
    assert body["nodes"][0]["observed_vram_mb"] is None
    assert body["nodes"][0]["gpu_temp_celsius"] is None

    summary = client.get("/v1/nexus/admin/observability/summary?window=1h")
    assert summary.status_code == 200
    summary_body = summary.json()
    assert summary_body["window"] == "1h"
    assert summary_body["golden_signals"]["business_qpm"] == 10.0
    assert summary_body["golden_signals"]["business_success_rate"] == 1.0
    assert summary_body["golden_signals"]["retried_or_healed_count"] == 1

    series = client.get("/v1/nexus/admin/observability/timeseries?window=1h")
    assert series.status_code == 200
    assert len(series.json()["points"]) == 1

    tiers = client.get("/v1/nexus/admin/model-tier-combos")
    assert tiers.status_code == 200
    tier_map = {item["tier"]: item for item in tiers.json()["data"]}
    assert tier_map["fast"]["status"] == "active"
    assert tier_map["quality"]["status"] == "standby"
    assert tier_map["reference"]["status"] == "unqualified"

    usage = client.get("/v1/nexus/workspaces/workspace-default/usage-summary")
    assert usage.status_code == 200
    assert len(usage.json()["daily_usage_7d"]) == 7

    bad_host = client.get(
        "/v1/nexus/workspaces/workspace-default/usage-summary",
        headers={"Host": "untrusted.invalid"},
    )
    assert bad_host.status_code == 403

    missing_usage = client.get("/v1/nexus/workspaces/workspace-missing/usage-summary")
    assert missing_usage.status_code == 404
    assert missing_usage.json()["error"]["code"] == "workspace_not_found"

    funnel = client.get("/v1/nexus/admin/jobs/funnel?workspace_id=workspace-default")
    assert funnel.status_code == 200
    assert funnel.json()["reconciling_unknown"] == 1

    # Invalid window & unknown query rejected with 400.
    bad_window = client.get("/v1/nexus/admin/observability/summary?window=90d")
    assert bad_window.status_code == 400
    assert bad_window.json()["error"]["code"] == "invalid_admin_observability_request"

    extra_query = client.get("/v1/nexus/admin/topology?foo=bar")
    assert extra_query.status_code == 400

    # Wrong method returns public 405 error envelope with Allow header.
    bad_method = client.post("/v1/nexus/admin/topology", headers={"X-Request-ID": "req-405-probe"})
    assert bad_method.status_code == 405
    assert "GET" in bad_method.headers.get("Allow", "")
    assert bad_method.json()["error"]["request_id"] == "req-405-probe"
    assert bad_method.json()["error"]["retryable"] is False

    # Unconfigured service returns 503 cleanly.
    unconfigured_client = TestClient(create_app(settings=_test_settings()))
    unavailable = unconfigured_client.get("/v1/nexus/admin/topology")
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "admin_observability_unavailable"


class _FakeDictCursor:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakeDictConnection:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self._responses = list(responses)
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    @contextmanager
    def transaction(self) -> Any:
        yield self

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeDictCursor:
        validate_portable_sql(sql)
        assert placeholder_count(sql) == len(params), (sql, params)
        self.executed.append((sql, params))
        rows = self._responses.pop(0) if self._responses else []
        return _FakeDictCursor(rows)


class _FakeDictPool:
    def __init__(self, connection: _FakeDictConnection) -> None:
        self._connection = connection

    @contextmanager
    def connection(self, *, timeout: float) -> Any:
        assert timeout > 0
        yield self._connection


def test_postgres_observability_sql_portability_and_dict_row_mapping() -> None:
    """Verify every SQL literal satisfies portable subset and binds exact ? params on dict_row."""
    for stmt in ALL_PORTABLE_STATEMENTS:
        validate_portable_sql(stmt)

    # Exercise PostgresAdminObservabilityReads against dict_row results.
    hist_row = {col: (1 if col == "lat_le_200_ms" else 0) for col in LATENCY_HISTOGRAM_COLUMNS}
    conn = _FakeDictConnection(
        [
            [
                {
                    "host_node_id": "node-1",
                    "node_state": "ready",
                    "memory_architecture": "unified",
                    "allocatable_vram_bytes": 32 * 1024 * 1024 * 1024,
                    "claimed_vram_bytes": 8 * 1024 * 1024 * 1024,
                    "quarantined_vram_bytes": 0,
                    "ready_instances": 1,
                    "draining_instances": 0,
                    "quarantined_instances": 0,
                    "active_slots": 2,
                    "max_active_slots": 8,
                }
            ],
            [{"active_resource_pools": 1, "quarantined_leases": 0}],
            [
                {
                    "bucket_minute": 30_000_000,
                    "pipeline_kind": "sync_asr",
                    "total_requests": 1,
                    "succeeded_requests": 1,
                    "failed_requests": 0,
                    "retried_requests": 0,
                    "audio_duration_ms": 1000,
                    "latency_sum_ms": 180,
                    "ttft_sum_ms": 0,
                    "ttft_count": 0,
                    "rtf_ppm_sum": 180_000,
                    "rtf_count": 1,
                    **hist_row,
                }
            ],
        ]
    )
    reads = PostgresAdminObservabilityReads(_FakeDictPool(conn))
    topo = reads.read_topology()
    assert topo.nodes[0].node_id == "node-1"
    assert topo.active_resource_pools == 1
    rollups = reads.read_minute_rollups(
        start_bucket_minute=29_999_999, end_bucket_minute=30_000_001
    )
    assert len(rollups) == 1
    assert rollups[0].histogram_counts[2] == 1

    # Exercise PostgresTelemetryRollupWriter insert and update branches.
    writer_conn = _FakeDictConnection(
        [
            [],  # minute not found -> INSERT
            [],  # insert minute
            [],  # day not found -> INSERT
            [],  # insert day
            [{"bucket_minute": 30_000_000}],  # minute exists -> UPDATE
            [],  # update minute
            [{"observed_minutes": 1}],  # day exists -> UPDATE
            [],  # update day
        ]
    )
    writer = PostgresTelemetryRollupWriter(_FakeDictPool(writer_conn))
    sample = TelemetryEventSample(
        occurred_at_us=1_798_876_800_000_000,
        pipeline_kind="sync_tts",
        succeeded=True,
        latency_ms=160,
        ttft_ms=110,
    )
    writer.record_sample(sample)
    writer.record_sample(sample)
    assert len(writer_conn.executed) == 8


def test_role_grants_manifest_matches_telemetry_rollup_schema() -> None:
    """Single-source parity check between role_grants.json and telemetry_rollup_schema.py."""
    root = Path(__file__).resolve().parents[3]
    manifest = json.loads(
        (root / "backend/src/speechnexus_backend/speech/infrastructure/role_grants.json").read_text(
            encoding="utf-8"
        )
    )
    assert "sn_admin_observability_reader" in manifest["carrier_memberships"]["sn_api_mux"]
    assert "sn_telemetry_writer" in manifest["carrier_memberships"]["sn_api_mux"]
    assert "sn_telemetry_writer" in manifest["carrier_memberships"]["sn_reconciler_mux"]

    reader_grants = manifest["roles"]["sn_admin_observability_reader"]
    assert set(reader_grants) == {f"speech.{t}" for t in ADMIN_OBSERVABILITY_READABLE_TABLES}
    for spec in reader_grants.values():
        assert spec == {"SELECT": ["*"], "INSERT": [], "UPDATE": [], "DELETE": False}

    writer_grants = manifest["roles"]["sn_telemetry_writer"]
    assert set(writer_grants) == {
        f"speech.{TELEMETRY_MINUTE_ROLLUPS_TABLE}",
        f"speech.{SLO_DAILY_WINDOWS_TABLE}",
    }
    assert writer_grants[f"speech.{TELEMETRY_MINUTE_ROLLUPS_TABLE}"]["UPDATE"] == list(
        TELEMETRY_MINUTE_ROLLUP_UPDATE_COLUMNS
    )
    assert writer_grants[f"speech.{SLO_DAILY_WINDOWS_TABLE}"]["UPDATE"] == list(
        SLO_DAILY_WINDOW_UPDATE_COLUMNS
    )
    assert writer_grants[f"speech.{TELEMETRY_MINUTE_ROLLUPS_TABLE}"]["DELETE"] is False
    assert writer_grants[f"speech.{SLO_DAILY_WINDOWS_TABLE}"]["DELETE"] is False
