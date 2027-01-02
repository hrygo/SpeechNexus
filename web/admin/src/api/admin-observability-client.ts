import { parse, type Contracts } from "@speechnexus/contracts/admin";
import { createValidatedClient } from "@speechnexus/contracts/admin-http";

export type ClusterTopologySnapshot = Contracts["ClusterTopologySnapshot"];
export type TopologyZoneSummary = Contracts["TopologyZoneSummary"];
export type TopologyComputeNode = Contracts["TopologyComputeNode"];
export type ObservabilitySummary = Contracts["ObservabilitySummary"];
export type ObservabilityTimeseries = Contracts["ObservabilityTimeseries"];
export type ModelTierCombo = Contracts["ModelTierCombo"];
export type ModelTierComboList = Contracts["ModelTierComboList"];
export type WorkspaceUsageSummary = Contracts["WorkspaceUsageSummary"];
export type AdminJobsFunnel = Contracts["AdminJobsFunnel"];
export type ResourcePoolList = Contracts["ResourcePoolList"];
export type ModelBindingList = Contracts["ModelBindingList"];
export type ModelInstanceList = Contracts["ModelInstanceList"];
export type AuditEventList = Contracts["AuditEventList"];

export type ObservabilityWindow = "1h" | "24h" | "7d" | "30d";

export class AdminReadError extends Error {
  constructor(
    readonly code: string,
    readonly status: number,
  ) {
    super(code);
  }
}

export interface QuarantineReleasePayload {
  leaseId: string;
  idempotencyKey: string;
  evidenceDigest: string;
  observedAt: string;
  reason: string;
}

export interface AdminObservabilityApi {
  getTopology(signal?: AbortSignal): Promise<ClusterTopologySnapshot>;
  getObservabilitySummary(
    window: ObservabilityWindow,
    signal?: AbortSignal,
  ): Promise<ObservabilitySummary>;
  getObservabilityTimeseries(
    window: ObservabilityWindow,
    signal?: AbortSignal,
  ): Promise<ObservabilityTimeseries>;
  listModelTierCombos(signal?: AbortSignal): Promise<ModelTierComboList>;
  listModelInstances(signal?: AbortSignal): Promise<ModelInstanceList>;
  listModelBindings(signal?: AbortSignal): Promise<ModelBindingList>;
  listResourcePools(signal?: AbortSignal): Promise<ResourcePoolList>;
  getWorkspaceUsageSummary(
    workspaceId: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceUsageSummary>;
  getJobsFunnel(workspaceId?: string, signal?: AbortSignal): Promise<AdminJobsFunnel>;
  listAuditEvents(signal?: AbortSignal): Promise<AuditEventList>;
  releaseQuarantinedLease(
    payload: QuarantineReleasePayload,
    signal?: AbortSignal,
  ): Promise<{ leaseId: string; leaseState: string; idempotentReplay: boolean }>;
}

const deadline = (signal?: AbortSignal) =>
  AbortSignal.any([...(signal ? [signal] : []), AbortSignal.timeout(15_000)]);

function errorCodeFrom(error: unknown, status: number): string {
  try {
    return parse("ErrorResponse", error).error.code;
  } catch {
    return `http_${status}`;
  }
}

export class AdminObservabilityClient implements AdminObservabilityApi {
  readonly #client: ReturnType<typeof createValidatedClient>;

  constructor(
    baseUrl: string = typeof window !== "undefined" ? window.location.origin : "http://127.0.0.1",
    fetchImpl: typeof globalThis.fetch = globalThis.fetch,
  ) {
    const origin = new URL(baseUrl).origin;
    this.#client = createValidatedClient(baseUrl, 2 * 1024 * 1024, (input, init) => {
      const request = new Request(input, { ...init, redirect: "error", cache: "no-store" });
      if (new URL(request.url).origin !== origin) {
        throw new Error("admin_same_origin_boundary");
      }
      return fetchImpl(request);
    });
  }

  #assertOk(response: Response, error: unknown): void {
    if (!response.ok) {
      throw new AdminReadError(errorCodeFrom(error, response.status), response.status);
    }
  }

  async getTopology(signal?: AbortSignal): Promise<ClusterTopologySnapshot> {
    const result = await this.#client.GET("/v1/nexus/admin/topology", {
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ClusterTopologySnapshot", result.data);
  }

  async getObservabilitySummary(
    window: ObservabilityWindow,
    signal?: AbortSignal,
  ): Promise<ObservabilitySummary> {
    const result = await this.#client.GET("/v1/nexus/admin/observability/summary", {
      params: { query: { window } },
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ObservabilitySummary", result.data);
  }

  async getObservabilityTimeseries(
    window: ObservabilityWindow,
    signal?: AbortSignal,
  ): Promise<ObservabilityTimeseries> {
    const result = await this.#client.GET("/v1/nexus/admin/observability/timeseries", {
      params: { query: { window } },
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ObservabilityTimeseries", result.data);
  }

  async listModelTierCombos(signal?: AbortSignal): Promise<ModelTierComboList> {
    const result = await this.#client.GET("/v1/nexus/admin/model-tier-combos", {
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ModelTierComboList", result.data);
  }

  async listModelInstances(signal?: AbortSignal): Promise<ModelInstanceList> {
    const result = await this.#client.GET("/v1/nexus/admin/model-instances", {
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ModelInstanceList", result.data);
  }

  async listModelBindings(signal?: AbortSignal): Promise<ModelBindingList> {
    const result = await this.#client.GET("/v1/nexus/admin/model-bindings", {
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ModelBindingList", result.data);
  }

  async listResourcePools(signal?: AbortSignal): Promise<ResourcePoolList> {
    const result = await this.#client.GET("/v1/nexus/admin/resource-pools", {
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("ResourcePoolList", result.data);
  }

  async getWorkspaceUsageSummary(
    workspaceId: string,
    signal?: AbortSignal,
  ): Promise<WorkspaceUsageSummary> {
    const result = await this.#client.GET("/v1/nexus/workspaces/{workspace_id}/usage-summary", {
      params: { path: { workspace_id: workspaceId } },
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("WorkspaceUsageSummary", result.data);
  }

  async getJobsFunnel(workspaceId?: string, signal?: AbortSignal): Promise<AdminJobsFunnel> {
    const result = await this.#client.GET("/v1/nexus/admin/jobs/funnel", {
      ...(workspaceId ? { params: { query: { workspace_id: workspaceId } } } : {}),
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("AdminJobsFunnel", result.data);
  }

  async listAuditEvents(signal?: AbortSignal): Promise<AuditEventList> {
    const result = await this.#client.GET("/v1/nexus/audit-events", {
      params: { query: { limit: 20 } },
      signal: deadline(signal),
    });
    this.#assertOk(result.response, result.error);
    return parse("AuditEventList", result.data);
  }

  async releaseQuarantinedLease(
    payload: QuarantineReleasePayload,
    signal?: AbortSignal,
  ): Promise<{ leaseId: string; leaseState: string; idempotentReplay: boolean }> {
    const result = await this.#client.POST(
      "/v1/nexus/admin/admission-leases/{lease_id}/quarantine-releases",
      {
        params: {
          path: { lease_id: payload.leaseId },
          header: { "Idempotency-Key": payload.idempotencyKey },
        },
        body: {
          evidence_kind: "operator_verified_instance_terminated",
          evidence_digest: payload.evidenceDigest,
          observed_at: payload.observedAt,
          reason: payload.reason,
        },
        signal: deadline(signal),
      },
    );
    this.#assertOk(result.response, result.error);
    const data = result.data as {
      lease_id: string;
      lease_state: string;
      idempotent_replay: boolean;
    };
    return {
      leaseId: data.lease_id,
      leaseState: data.lease_state,
      idempotentReplay: data.idempotent_replay,
    };
  }
}
