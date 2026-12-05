import { parse } from "@speechnexus/contracts/realtime-events";
import { AsrStream, fingerprint, freeze, type RealtimeEvent } from "./asr-stream";
import { identity, type RealtimeSession } from "./realtime-client";
import { TtsStream, type TtsAudio } from "./tts-stream";

type Ready = Extract<RealtimeEvent, { type: "nexus.session.ready" }>;
type Done = Extract<RealtimeEvent, { type: "nexus.operation.done" }>;
type Closed = Extract<RealtimeEvent, { type: "nexus.session.closed" }>;
type Lane = "asr" | "tts";
type Stage = Readonly<{ id: string; done: Done | null }>;
type Stages = Readonly<Record<Lane, Stage | null>>;

const MAX_EVENTS = 300_000;

/** Observes one public session and projects its original events to the two media lanes. */
export class DuplexStream {
  readonly asr: AsrStream;
  readonly tts: TtsStream;
  #epoch: number | null = null;
  #seq = -1;
  #created = false;
  #ended = false;
  #events = new Map<string, string>();
  #operations: Stages = freeze({ asr: null, tts: null });

  constructor(private readonly expected: RealtimeSession) {
    const config = expected.effective_configuration;
    identity(!!config.profile && !!config.models.asr && !!config.models.tts && !!config.voice);
    this.asr = new AsrStream({
      sessionId: expected.id,
      expected,
      mode: "nexus",
      duplex: true,
    });
    this.tts = new TtsStream(expected, true);
  }

  getOperations = () => this.#operations;

  /** The socket owner delivers messages in order and waits for each projection. */
  async receive(input: unknown): Promise<TtsAudio | null> {
    const event = parse("RealtimeEvent", input);
    identity(typeof event.event_id === "string");
    identity(
      new TextEncoder().encode(JSON.stringify(event)).byteLength <=
        (this.asr.getSnapshot().limits?.max_message_bytes ??
          this.expected.limits.max_message_bytes),
    );
    if ("seq" in event) {
      identity(event.session_id === this.expected.id);
      identity(Number.isSafeInteger(event.seq) && event.seq >= 0);
      identity(Number.isSafeInteger(event.stream_epoch) && event.stream_epoch > 0);
      identity(this.#epoch === null || this.#epoch === event.stream_epoch);
    }
    const content = await fingerprint(event);
    const previous = this.#events.get(event.event_id);
    if (previous !== undefined) {
      identity(previous === content);
      return null;
    }
    identity(!this.#ended && this.#events.size < MAX_EVENTS);
    if ("seq" in event) identity(event.seq === this.#seq + 1);
    if (event.type !== "session.created") identity(this.#created);
    if (event.type !== "session.created" && event.type !== "nexus.session.ready")
      identity(this.#epoch !== null);

    let audio: TtsAudio | null = null;
    switch (event.type) {
      case "session.created":
        identity(!this.#created);
        this.asr.receive(event);
        this.#created = true;
        break;
      case "nexus.session.ready":
        this.#validateReady(event);
        this.asr.receive(event);
        await this.tts.receive(event);
        this.#epoch = event.stream_epoch;
        break;
      case "nexus.session.updated":
      case "nexus.session.gap":
      case "nexus.session.closed":
        identity(event.operation_id == null);
        if (event.type === "nexus.session.closed") this.#validateClose(event);
        this.asr.receive(event);
        await this.tts.receive(event);
        this.#ended = event.type !== "nexus.session.updated";
        break;
      case "nexus.operation.done":
        identity(event.kind === "asr" || event.kind === "tts");
        audio = await this.#stageEvent(event.kind, event, event);
        break;
      case "nexus.transcription.hypothesis":
      case "nexus.transcription.segment_closed":
      case "nexus.transcription.metadata":
        await this.#stageEvent("asr", event);
        break;
      case "nexus.tts.started":
      case "nexus.tts.text_ack":
      case "nexus.tts.audio.delta":
        audio = await this.#stageEvent("tts", event);
        break;
      case "error":
        if (event.error.code === "tts_stage_cancel_requested") this.tts.markCancelRequested();
        else if (event.error.code !== "tts_cancellation_outcome_unknown") this.asr.receive(event);
        break;
      default:
        if ("operation_id" in event) identity(event.operation_id == null);
        this.asr.receive(event);
    }
    this.#events.set(event.event_id, content);
    if ("seq" in event) this.#seq = event.seq;
    return audio;
  }

  #validateReady(event: Ready) {
    const config = event.effective_configuration;
    const expected = this.expected.effective_configuration;
    identity(this.#epoch === null && event.operation_id == null);
    for (const [actual, admitted] of [
      [config.profile, expected.profile],
      [config.models.asr, expected.models.asr],
      [config.models.tts, expected.models.tts],
      [config.voice, expected.voice],
    ])
      identity(
        !!actual &&
          !!admitted &&
          actual.id === admitted.id &&
          actual.revision === admitted.revision,
      );
    identity(!!config.parameters.asr && !!config.parameters.tts);
    identity(
      config.policy_revision === expected.policy_revision &&
        (config.catalog_revision === undefined ||
          config.catalog_revision === expected.catalog_revision),
    );
    for (const [key, value] of Object.entries(event.limits)) {
      const limit = this.expected.limits[key as keyof Ready["limits"]];
      identity(Number.isSafeInteger(value) && value === limit);
    }
    identity(
      Number.isSafeInteger(event.input_credit_samples) &&
        event.input_credit_samples <= event.limits.input_credit_samples &&
        event.limits.input_credit_samples <= 48000 &&
        event.limits.max_session_duration_ms <= 8 * 60 * 60 * 1000,
    );
  }

  async #stageEvent(
    lane: Lane,
    event: RealtimeEvent & { operation_id?: string | null },
    done: Done | null = null,
  ) {
    const id = event.operation_id;
    const old = this.#operations[lane];
    const other = this.#operations[lane === "asr" ? "tts" : "asr"];
    identity(typeof id === "string" && id !== other?.id);
    identity(!old || (old.id === id && old.done === null));
    let audio: TtsAudio | null = null;
    if (lane === "asr") this.asr.receive(event);
    else audio = await this.tts.receive(event);
    if (!old || done) this.#operations = freeze({ ...this.#operations, [lane]: { id, done } });
    return audio;
  }

  #validateClose(event: Closed) {
    identity(
      event.operations.length === 2 && new Set(event.operations.map((ref) => ref.kind)).size === 2,
    );
    for (const ref of event.operations) {
      const observed = this.#operations[ref.kind];
      identity(
        !!observed?.done &&
          ref.operation_id === observed.id &&
          ref.status === observed.done.status &&
          (ref.receipt_id ?? null) === (observed.done.receipt?.receipt_id ?? null),
      );
      if (event.cleanup_state === "complete" || event.cleanup_state === "not_required")
        identity(["complete", "not_required"].includes(observed.done.cleanup_state));
    }
  }
}
