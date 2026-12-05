// Generated HTTP validation entrypoints; do not edit.
import openapiFetch from "openapi-fetch";
import { createHttpValidator } from "./http-runtime.mjs";
import bundle from "./speechnexus_contracts/realtime_tts_engine-http.schema.json" with { type: "json" };
import { validators } from "./speechnexus_contracts/realtime_tts_engine-http.validators.generated.mjs";
import type { paths } from "./realtime_tts_engine.generated";
export { ContractValidationError } from "./errors.mjs";
export type HttpOperation = "observeRealtimeTtsRetirement";
type HttpPaths = Pick<paths, "/v1/nexus/realtime-tts/units/{request_id}/retirement">;
const validator = createHttpValidator(bundle, validators);
export function validateRequest<T>(operation: HttpOperation, value: T): T {
  return validator.validateRequest(operation, value);
}
export function validateResponse<T>(operation: HttpOperation, status: number, value: T): T {
  return validator.validateResponse(operation, status, value);
}
export function createValidatedClient(
  baseUrl: string,
  maxJsonBytes: number,
  fetch?: typeof globalThis.fetch,
) {
  const client = openapiFetch<HttpPaths>({
    baseUrl,
    redirect: "error",
    ...(fetch ? { fetch } : {}),
  });
  client.use(validator.middleware(baseUrl, maxJsonBytes));
  return client;
}
