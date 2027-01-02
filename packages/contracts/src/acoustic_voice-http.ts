// Generated HTTP validation entrypoints; do not edit.
import openapiFetch from "openapi-fetch";
import { createHttpValidator } from "./http-runtime.mjs";
import bundle from "./speechnexus_contracts/acoustic_voice-http.schema.json" with { type: "json" };
import { validators } from "./speechnexus_contracts/acoustic_voice-http.validators.generated.mjs";
import type { paths } from "./speech.generated";
export { ContractValidationError } from "./errors.mjs";
export type HttpOperation =
  | "runAssetAcousticPreflight"
  | "previewPauseSplit"
  | "listVoiceFamiliesV2"
  | "activateVoiceRevision";
type HttpPaths = {
  "/v1/nexus/assets/{asset_id}/acoustic-preflight": Pick<
    paths["/v1/nexus/assets/{asset_id}/acoustic-preflight"],
    "parameters" | "post"
  >;
  "/v1/nexus/profiles/pause-split-preview": Pick<
    paths["/v1/nexus/profiles/pause-split-preview"],
    "parameters" | "post"
  >;
  "/v2/nexus/voices": Pick<paths["/v2/nexus/voices"], "parameters" | "get">;
  "/v1/nexus/voices/{voice_id}/revisions/{revision}/activations": Pick<
    paths["/v1/nexus/voices/{voice_id}/revisions/{revision}/activations"],
    "parameters" | "post"
  >;
};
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
