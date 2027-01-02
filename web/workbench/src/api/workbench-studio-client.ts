import { createValidatedClient } from "@speechnexus/contracts/acoustic-voice-http";

const MAX_JSON_BYTES = 2 * 1024 * 1024;

export interface AcousticHealthMetrics {
  readonly snr_db: number;
  readonly peak_dbtp: number;
  readonly rt60_s: number | null;
  readonly rt60_status: "measured" | "insufficient_decay_tail";
  readonly speech_ratio: number;
  readonly clipping_detected: boolean;
}

export interface AcousticHealthChecks {
  readonly snr_passed: boolean;
  readonly peak_passed: boolean;
  readonly rt60_passed: boolean;
  readonly speech_ratio_passed: boolean;
}

export interface AcousticProfile3D {
  readonly warmth: number;
  readonly brightness: number;
  readonly pace: number;
}

export interface AcousticPreflightReport {
  readonly object: "nexus.acoustic_preflight";
  readonly asset_id: string;
  readonly duration_ms: number;
  readonly sample_rate_hz: number;
  readonly channels: number;
  readonly overall_status: "pass" | "warn" | "reject";
  readonly metrics: AcousticHealthMetrics;
  readonly checks: AcousticHealthChecks;
  readonly suggested_trim_ms: { readonly start_ms: number; readonly end_ms: number };
  readonly acoustic_profile: AcousticProfile3D;
  readonly waveform_peaks: readonly number[];
}

export interface VoiceRevisionTimelineItem {
  readonly revision: string;
  readonly revision_id: string;
  readonly selected: boolean;
  readonly status: "published" | "retired" | "disabled";
  readonly published_at: string;
  readonly retired_at: string | null;
}

export interface VoiceFamilyV2 {
  readonly object: "nexus.voice_family";
  readonly voice_id: string;
  readonly display_name: string;
  readonly source_type: "builtin" | "designed" | "cloned";
  readonly active_revision: string | null;
  readonly languages: readonly string[];
  readonly audio_formats: readonly string[];
  readonly revisions: readonly VoiceRevisionTimelineItem[];
}

export interface VoiceFamilyListV2 {
  readonly object: "nexus.list";
  readonly data: readonly VoiceFamilyV2[];
  readonly has_more: boolean;
  readonly next_cursor: string | null;
}

export interface VoiceRevisionActivationReceipt {
  readonly object: "nexus.voice_activation";
  readonly voice_id: string;
  readonly active_revision: string;
  readonly previous_active_revision: string | null;
  readonly revision_id: string;
  readonly updated_at: string;
  readonly replayed: boolean;
}

export class AcousticVoiceError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, message?: string) {
    super(message ?? `Acoustic voice request failed (${status}: ${code})`);
    this.name = "AcousticVoiceError";
    this.status = status;
    this.code = code;
  }
}

export interface AcousticVoiceApi {
  runAcousticPreflight(
    assetId: string,
    thresholds?: {
      min_snr_db?: number;
      max_peak_dbtp?: number;
      max_rt60_s?: number;
      min_speech_ratio?: number;
    },
    signal?: AbortSignal,
  ): Promise<AcousticPreflightReport>;
  listVoiceFamiliesV2(
    query?: { source_type?: "builtin" | "designed" | "cloned"; limit?: number; cursor?: string },
    signal?: AbortSignal,
  ): Promise<VoiceFamilyListV2>;
  activateVoiceRevision(
    voiceId: string,
    revision: string,
    body: { expected_active_revision: string | null; reason?: string },
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<VoiceRevisionActivationReceipt>;
}

function extractErrorCode(error: unknown, fallback: string): string {
  if (
    typeof error === "object" &&
    error !== null &&
    "error" in error &&
    typeof (error as { error?: { code?: unknown } }).error?.code === "string"
  ) {
    return (error as { error: { code: string } }).error.code;
  }
  return fallback;
}

function resolveOrigin(): string {
  if (typeof window !== "undefined" && window.location?.origin) {
    return window.location.origin;
  }
  return "http://127.0.0.1";
}

/**
 * Contract-validated client for SpeechNexus acoustic preflight and v2 voice family
 * lifecycle endpoints, powered exclusively by @speechnexus/contracts/acoustic-voice-http.
 */
export class AcousticVoiceClient implements AcousticVoiceApi {
  readonly #client: ReturnType<typeof createValidatedClient>;

  constructor(fetchImpl?: typeof globalThis.fetch, baseUrl: string = resolveOrigin()) {
    this.#client = createValidatedClient(baseUrl, MAX_JSON_BYTES, fetchImpl);
  }

  async runAcousticPreflight(
    assetId: string,
    thresholds: {
      min_snr_db?: number;
      max_peak_dbtp?: number;
      max_rt60_s?: number;
      min_speech_ratio?: number;
    } = {},
    signal?: AbortSignal,
  ): Promise<AcousticPreflightReport> {
    const reply = await this.#client.POST("/v1/nexus/assets/{asset_id}/acoustic-preflight", {
      params: { path: { asset_id: assetId } },
      body: thresholds,
      signal: signal ?? null,
    });
    if (!reply.response.ok || !reply.data) {
      throw new AcousticVoiceError(
        reply.response.status,
        extractErrorCode(reply.error, "acoustic_preflight_failed"),
      );
    }
    return reply.data;
  }

  async listVoiceFamiliesV2(
    query: {
      source_type?: "builtin" | "designed" | "cloned";
      limit?: number;
      cursor?: string;
    } = {},
    signal?: AbortSignal,
  ): Promise<VoiceFamilyListV2> {
    const reply = await this.#client.GET("/v2/nexus/voices", {
      params: { query },
      signal: signal ?? null,
    });
    if (!reply.response.ok || !reply.data) {
      throw new AcousticVoiceError(
        reply.response.status,
        extractErrorCode(reply.error, "voice_families_read_failed"),
      );
    }
    return reply.data;
  }

  async activateVoiceRevision(
    voiceId: string,
    revision: string,
    body: { expected_active_revision: string | null; reason?: string },
    idempotencyKey: string,
    signal?: AbortSignal,
  ): Promise<VoiceRevisionActivationReceipt> {
    const reply = await this.#client.POST(
      "/v1/nexus/voices/{voice_id}/revisions/{revision}/activations",
      {
        params: {
          path: { voice_id: voiceId, revision },
          header: { "Idempotency-Key": idempotencyKey },
        },
        body,
        signal: signal ?? null,
      },
    );
    if (!reply.response.ok || !reply.data) {
      throw new AcousticVoiceError(
        reply.response.status,
        extractErrorCode(reply.error, "voice_activation_failed"),
      );
    }
    return reply.data;
  }
}
