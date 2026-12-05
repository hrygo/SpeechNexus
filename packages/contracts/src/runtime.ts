// Generated from contracts/bindings.json; do not edit.
import { createProfileParser } from "./profile-runtime.mjs";
export { ContractValidationError } from "./errors.mjs";
import { validators } from "./speechnexus_contracts/runtime.validators.generated.mjs";
import type { components } from "./runtime.generated";
export type { components } from "./runtime.generated";
export type Contracts = Pick<
  components["schemas"],
  | "RuntimeInstanceIntentRequest"
  | "RuntimeInstanceIntentResponse"
  | "RuntimeQualificationObservationResponse"
  | "RuntimeContinuityObservationResponse"
  | "NodeReconcileRequest"
  | "RuntimeControlErrorResponse"
>;
const parseValue = createProfileParser(validators);
export function parse<K extends keyof Contracts>(name: K, value: unknown): Contracts[K] {
  return parseValue(name, value) as Contracts[K];
}
import openapiFetch from "openapi-fetch";
import type { paths } from "./runtime.generated";
export type { paths } from "./runtime.generated";
export function createClient(baseUrl: string, fetch?: typeof globalThis.fetch) {
  return openapiFetch<paths>({ baseUrl, ...(fetch ? { fetch } : {}) });
}
