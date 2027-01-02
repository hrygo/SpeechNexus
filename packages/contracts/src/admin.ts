// Generated from contracts/bindings.json; do not edit.
import { createProfileParser } from "./profile-runtime.mjs";
export { ContractValidationError } from "./errors.mjs";
import { validators } from "./speechnexus_contracts/admin.validators.generated.mjs";
import type { components } from "./admin.generated";
export type { components } from "./admin.generated";
export type Contracts = Pick<
  components["schemas"],
  | "WorkspaceCreateRequest"
  | "WorkspacePatch"
  | "Workspace"
  | "WorkspaceList"
  | "ErrorResponse"
  | "ProfileRevisionCreateRequest"
  | "ModelBindingCreateRequest"
  | "ProfilePublicationRequest"
  | "ProfileActivationRequest"
  | "ProfilePublishedRevision"
  | "ModelBindingActivationRequest"
  | "ModelBindingSummary"
  | "ModelBindingList"
  | "ResourcePool"
  | "ResourcePoolList"
  | "CapacityManifestRecord"
  | "QualificationReportRecord"
  | "AuditEvent"
  | "AuditEventList"
  | "AuditChangeSummary"
  | "ModelInstanceList"
  | "ModelRuntimeInstance"
  | "TopologyZoneSummary"
  | "TopologyComputeNode"
  | "StorageWitnessSummary"
  | "ClusterTopologySnapshot"
  | "GoldenSignalsSummary"
  | "PipelineLatencyQuantiles"
  | "SloDailyWindow"
  | "SloBudgetSummary"
  | "ObservabilitySummary"
  | "ObservabilityTimeseriesPoint"
  | "ObservabilityTimeseries"
  | "ModelTierCombo"
  | "ModelTierComboList"
  | "WorkspaceQuotaSnapshot"
  | "WorkspaceDailyUsageBucket"
  | "WorkspaceUsageSummary"
  | "AdminJobsFunnel"
>;
const parseValue = createProfileParser(validators);
export function parse<K extends keyof Contracts>(name: K, value: unknown): Contracts[K] {
  return parseValue(name, value) as Contracts[K];
}
import openapiFetch from "openapi-fetch";
import type { paths } from "./admin.generated";
export type { paths } from "./admin.generated";
export function createClient(baseUrl: string, fetch?: typeof globalThis.fetch) {
  return openapiFetch<paths>({ baseUrl, ...(fetch ? { fetch } : {}) });
}
