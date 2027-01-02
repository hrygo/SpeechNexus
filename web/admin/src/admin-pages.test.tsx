import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type {
  AdminObservabilityApi,
  ClusterTopologySnapshot,
  ModelTierCombo,
  ObservabilitySummary,
} from "./api/admin-observability-client";
import { App } from "./App";
import { ModelTierComboCard } from "./components/ModelTierComboCard";
import { TaskRecoveryInspector } from "./pages/TaskRecoveryPage";

function invokeReactOnClick(element: HTMLElement): "invoked" | "missing" {
  const key = Object.keys(element).find((name) => name.startsWith("__reactProps$"));
  if (!key) return "missing";
  const props = (element as unknown as Record<string, { onClick?: (e: unknown) => void }>)[key];
  if (!props || typeof props.onClick !== "function") return "missing";
  props.onClick({ preventDefault() {}, stopPropagation() {} });
  return "invoked";
}

function createFakeApi(overrides: Partial<AdminObservabilityApi> = {}): AdminObservabilityApi {
  const topology: ClusterTopologySnapshot = {
    object: "nexus.admin.topology",
    generated_at: "2027-01-02T08:00:00Z",
    zones: [
      {
        zone_id: "edge_ingress",
        label: "接入网关",
        status: "healthy",
        active_units: 1,
        total_units: 1,
        detail: "ready",
      },
      {
        zone_id: "control_plane",
        label: "控制与业务面",
        status: "healthy",
        active_units: 1,
        total_units: 1,
        detail: "ready",
      },
      {
        zone_id: "compute_pool",
        label: "受管计算节点池",
        status: "healthy",
        active_units: 1,
        total_units: 1,
        detail: "1/1 ready nodes",
      },
      {
        zone_id: "state_witness",
        label: "权威状态与存储见证",
        status: "healthy",
        active_units: 2,
        total_units: 2,
        detail: "db=ok, storage=ok",
      },
    ],
    nodes: [
      {
        node_id: "node-gpu-01",
        node_state: "ready",
        memory_architecture: "unified",
        allocatable_vram_mb: 65536,
        claimed_vram_mb: 16384,
        quarantined_vram_mb: 0,
        observed_vram_mb: null,
        gpu_temp_celsius: null,
        telemetry_source: "declared_only",
        ready_instances: 2,
        draining_instances: 0,
        quarantined_instances: 0,
        active_slots: 3,
        max_active_slots: 12,
      },
    ],
    storage_witness: {
      database_status: "ok",
      object_storage_status: "ok",
      active_resource_pools: 2,
      quarantined_leases: 0,
    },
  };

  const dailyWindows = Array.from({ length: 30 }, (_, idx) => ({
    day: `2026-12-${String((idx % 28) + 1).padStart(2, "0")}`,
    status: "missing" as const,
    availability_ratio: null,
    total_requests: 0,
  }));

  const summary: ObservabilitySummary = {
    object: "nexus.admin.observability_summary",
    window: "24h",
    generated_at: "2027-01-02T08:00:00Z",
    golden_signals: {
      active_concurrency_slots: { current: 0, capacity: 8 },
      business_qpm: null,
      asr_rtf: { p50: null, p95: null },
      tts_ttft_ms: { p50: null, p95: null },
      business_success_rate: null,
      retried_or_healed_count: 0,
    },
    pipeline_latencies: [
      {
        pipeline_kind: "sync_asr",
        total_requests: 0,
        succeeded_requests: 0,
        failed_requests: 0,
        p50_ms: null,
        p95_ms: null,
        p99_ms: null,
      },
      {
        pipeline_kind: "async_file_asr",
        total_requests: 0,
        succeeded_requests: 0,
        failed_requests: 0,
        p50_ms: null,
        p95_ms: null,
        p99_ms: null,
      },
      {
        pipeline_kind: "sync_tts",
        total_requests: 0,
        succeeded_requests: 0,
        failed_requests: 0,
        p50_ms: null,
        p95_ms: null,
        p99_ms: null,
      },
      {
        pipeline_kind: "voice_craft",
        total_requests: 0,
        succeeded_requests: 0,
        failed_requests: 0,
        p50_ms: null,
        p95_ms: null,
        p99_ms: null,
      },
      {
        pipeline_kind: "realtime_stream",
        total_requests: 0,
        succeeded_requests: 0,
        failed_requests: 0,
        p50_ms: null,
        p95_ms: null,
        p99_ms: null,
      },
    ],
    slo_budget: {
      target_ratio: 0.995,
      observed_days: 0,
      remaining_budget_ratio: null,
      daily_windows: dailyWindows,
    },
  };

  return {
    getTopology: vi.fn().mockResolvedValue(topology),
    getObservabilitySummary: vi.fn().mockResolvedValue(summary),
    getObservabilityTimeseries: vi.fn().mockResolvedValue({
      object: "nexus.admin.observability_timeseries",
      window: "24h",
      step_seconds: 300,
      generated_at: "2027-01-02T08:00:00Z",
      points: [],
    }),
    listModelTierCombos: vi.fn().mockResolvedValue({
      object: "nexus.list",
      data: [
        {
          tier: "fast",
          status: "active",
          qualified: true,
          binding_ids: ["binding-fast-asr"],
          active_instances: 1,
          active_slots: 2,
          max_active_slots: 8,
          declared_vram_mb: 8192,
        },
        {
          tier: "quality",
          status: "standby",
          qualified: true,
          binding_ids: ["binding-quality-asr"],
          active_instances: 0,
          active_slots: 0,
          max_active_slots: 0,
          declared_vram_mb: 0,
        },
        {
          tier: "reference",
          status: "unqualified",
          qualified: false,
          binding_ids: [],
          active_instances: 0,
          active_slots: 0,
          max_active_slots: 0,
          declared_vram_mb: 0,
        },
      ],
    }),
    listModelInstances: vi.fn().mockResolvedValue({
      object: "nexus.list",
      data: [],
      has_more: false,
      next_cursor: null,
    }),
    listModelBindings: vi.fn().mockResolvedValue({
      object: "nexus.list",
      data: [],
    }),
    listResourcePools: vi.fn().mockResolvedValue({
      object: "nexus.list",
      data: [],
    }),
    getWorkspaceUsageSummary: vi.fn().mockResolvedValue({
      object: "nexus.workspace_usage_summary",
      workspace_id: "workspace-default",
      generated_at: "2027-01-02T08:00:00Z",
      quota: {
        configured: false,
        max_concurrent_attempts: 0,
        held_slots: 0,
        quarantined_slots: 0,
        overflow_policy: "reject_immediately",
        policy_revision: null,
      },
      daily_usage_7d: Array.from({ length: 7 }, (_, idx) => ({
        day: `2026-12-${String(26 + idx).padStart(2, "0")}`,
        asr_jobs: 0,
        tts_jobs: 0,
        voice_jobs: 0,
        succeeded_jobs: 0,
        failed_jobs: 0,
      })),
    }),
    getJobsFunnel: vi.fn().mockResolvedValue({
      object: "nexus.admin.jobs_funnel",
      workspace_id: null,
      generated_at: "2027-01-02T08:00:00Z",
      queued: 3,
      running: 1,
      reconciling_unknown: 1,
      terminal_24h: 19,
    }),
    listAuditEvents: vi.fn().mockResolvedValue({
      object: "nexus.list",
      data: [],
      has_more: false,
      next_cursor: null,
    }),
    releaseQuarantinedLease: vi.fn().mockResolvedValue({
      leaseId: "lease-01",
      leaseState: "released",
      idempotentReplay: false,
    }),
    ...overrides,
  };
}

describe("AdminUI 6-screen live data & two-layer disabled guards", () => {
  it("loads Overview topology only after explicit click and honestly marks declared_only telemetry", async () => {
    const base = createFakeApi();
    const getTopology = vi.fn(() => base.getTopology());
    const api = createFakeApi({ getTopology });
    render(<App api={api} initialRoute="overview" />);

    expect(getTopology).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "读取集群拓扑快照" }));
    await waitFor(() => expect(getTopology).toHaveBeenCalledTimes(1));

    expect(screen.getByText(/node-gpu-01/)).toBeInTheDocument();
    expect(screen.getByText(/仅声明预算/)).toBeInTheDocument();
  });

  it("renders honest unobserved null and missing states on Observability screen", async () => {
    const base = createFakeApi();
    const getObservabilitySummary = vi.fn<AdminObservabilityApi["getObservabilitySummary"]>(
      (window, signal) => base.getObservabilitySummary(window, signal),
    );
    const api = createFakeApi({ getObservabilitySummary });
    render(<App api={api} initialRoute="observability" />);

    expect(getObservabilitySummary).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "读取 24h 监控与 SLO 快照" }));

    await waitFor(() => expect(getObservabilitySummary).toHaveBeenCalledWith("24h"));
    expect(screen.getAllByText("无采样").length).toBeGreaterThanOrEqual(3);
  });

  it("enforces two-layer disabled guard on unqualified ModelTierComboCard", () => {
    const onInspect = vi.fn();
    const unqualified: ModelTierCombo = {
      tier: "reference",
      status: "unqualified",
      qualified: false,
      binding_ids: [],
      active_instances: 0,
      active_slots: 0,
      max_active_slots: 0,
      declared_vram_mb: 0,
    };

    render(<ModelTierComboCard combo={unqualified} onInspect={onInspect} />);
    const button = screen.getByRole<HTMLButtonElement>("button", { name: "需先完成资格报告" });

    // Layer 0: presentation disabled
    expect(button).toBeDisabled();
    // Layer 1: strip disabled attribute and click -> must not invoke
    button.disabled = false;
    fireEvent.click(button);
    expect(onInspect).not.toHaveBeenCalled();
    // Layer 2: direct React onClick handler invocation -> early return guard holds
    expect(invokeReactOnClick(button)).toBe("invoked");
    expect(onInspect).not.toHaveBeenCalled();
  });

  it("enforces two-layer disabled guard on quarantined lease release until evidence digest is valid", () => {
    const base = createFakeApi();
    const releaseQuarantinedLease = vi.fn<AdminObservabilityApi["releaseQuarantinedLease"]>(
      (payload, signal) => base.releaseQuarantinedLease(payload, signal),
    );
    const api = createFakeApi({ releaseQuarantinedLease });
    render(<TaskRecoveryInspector api={api} />);

    const button = screen.getByRole<HTMLButtonElement>("button", {
      name: "确认证据并释放隔离租约",
    });

    // Layer 0: presentation disabled when inputs empty
    expect(button).toBeDisabled();
    // Layer 1: strip disabled attribute and click -> must not submit
    button.disabled = false;
    fireEvent.click(button);
    expect(releaseQuarantinedLease).not.toHaveBeenCalled();
    // Layer 2: direct React onClick invocation -> application guard blocks submit
    expect(invokeReactOnClick(button)).toBe("invoked");
    expect(releaseQuarantinedLease).not.toHaveBeenCalled();
  });
});
