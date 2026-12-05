import { parse as parseEvent } from "@speechnexus/contracts/realtime-events";
import { describe, expect, it } from "vitest";
import { DuplexStream } from "./duplex-stream";
import { encodePcm } from "./pcm";
import { created, event } from "./realtime-fixtures";
import { duplexConnection as connection, ttsCommand, ttsPcm, ttsRequest } from "./tts-fixtures";

async function active() {
  const { rest, handshake } = connection();
  const stream = new DuplexStream(rest);
  await stream.receive(created());
  await stream.receive(handshake);
  return stream;
}

const start = (operationId: string, seq = 1) =>
  event(
    "nexus.tts.started",
    {
      operation_id: operationId,
      utterance_id: "utterance-1",
      audio: ttsRequest().audio!.output,
      text_credit: 100,
    },
    seq,
  );

const segment = (operationId: string, seq = 2) =>
  event(
    "nexus.transcription.segment_closed",
    {
      operation_id: operationId,
      segment_id: "segment-1",
      item_id: "item-1",
      content_index: 0,
      reason: "client_commit",
      sample_span: { start: 0, end: 2400 },
    },
    seq,
  );

const done = (kind: "asr" | "tts", seq: number) =>
  event(
    "nexus.operation.done",
    {
      operation_id: `${kind}-original`,
      kind,
      status: "cancelled",
      cleanup_state: "complete",
    },
    seq,
  );

const terminal = (operations: unknown[]) =>
  event("nexus.session.closed", { status: "closed", cleanup_state: "complete", operations }, 3);

const cancelledStages = [
  { kind: "asr", operation_id: "asr-original", status: "cancelled" },
  { kind: "tts", operation_id: "tts-original", status: "cancelled" },
];

describe("one public duplex stream", () => {
  it("keeps mic credit and caption ordering while independently playing attributed TTS PCM", async () => {
    const stream = await active();
    stream.tts.command(ttsCommand("start"));
    await stream.receive(start("tts-original"));
    await stream.asr.command({
      type: "input_audio_buffer.append",
      event_id: "mic",
      audio: encodePcm(new Float32Array(2400)),
    });
    await stream.receive(segment("asr-original"));
    stream.tts.command(ttsCommand("append_text", { text_seq: 1, text: "你好" }));
    await stream.receive(
      event("nexus.input.ack", { accepted_through_sample: 2400, credit_samples: 21600 }, 3),
    );
    await stream.receive(
      event(
        "nexus.tts.text_ack",
        {
          operation_id: "tts-original",
          utterance_id: "utterance-1",
          accepted_through_text_seq: 1,
          text_credit: 98,
        },
        4,
      ),
    );
    stream.tts.command(ttsCommand("finish_text"));
    await stream.receive({
      type: "conversation.item.input_audio_transcription.completed",
      event_id: "final-caption",
      item_id: "item-1",
      content_index: 0,
      transcript: "最终字幕",
      usage: { type: "duration", seconds: 0.1 },
    });
    const pcm = event(
      "nexus.tts.audio.delta",
      {
        operation_id: "tts-original",
        utterance_id: "utterance-1",
        sample_count: 3,
        chunk_seq: 1,
        start_sample: 0,
        audio: ttsPcm(),
      },
      5,
    );
    expect(await stream.receive(pcm)).toEqual({
      operationId: "tts-original",
      utteranceId: "utterance-1",
      startSample: 0,
      samples: new Float32Array([0, 0.5, -1]),
    });
    expect(await stream.receive(Object.fromEntries(Object.entries(pcm).reverse()))).toBeNull();
    expect(stream.asr.getSnapshot()).toMatchObject({
      seq: 3,
      accepted: 2400,
      segments: [{ final: "最终字幕", operationId: "asr-original" }],
    });
    expect(stream.tts.getSnapshot()).toMatchObject({
      seq: 5,
      utterance: { received: 3, operationId: "tts-original" },
    });
    expect(stream.getOperations()).toMatchObject({
      asr: { id: "asr-original", done: null },
      tts: { id: "tts-original", done: null },
    });
    const succeeded = (kind: "asr" | "tts", seq: number) =>
      event(
        "nexus.operation.done",
        {
          kind,
          operation_id: `${kind}-original`,
          status: "succeeded",
          cleanup_state: "complete",
          receipt: {
            receipt_id: `${kind}-receipt`,
            requested: {},
            effective: {},
            observed: {},
            missing: [],
            unknown: [],
          },
        },
        seq,
      );
    await stream.receive(succeeded("asr", 6));
    await stream.receive(succeeded("tts", 7));
    const closed = event(
      "nexus.session.closed",
      {
        cleanup_state: "complete",
        status: "closed",
        operations: [
          {
            kind: "asr",
            operation_id: "asr-original",
            status: "succeeded",
            receipt_id: "asr-receipt",
          },
          {
            kind: "tts",
            operation_id: "tts-original",
            status: "succeeded",
            receipt_id: "tts-receipt",
          },
        ],
      },
      8,
    );
    await stream.receive(closed);
    expect(stream.asr.getSnapshot().operations[0]).toMatchObject({ receiptId: "asr-receipt" });
    expect(stream.tts.getSnapshot().utterance?.done?.receipt?.receipt_id).toBe("tts-receipt");
  });

  it("rejects a globally skipped sequence and a change of session or epoch", async () => {
    const stream = await active();
    await expect(stream.receive(segment("asr-original", 2))).rejects.toThrow();
    await expect(
      stream.receive({ ...segment("asr-original", 1), session_id: "another-session" }),
    ).rejects.toThrow();
    await expect(
      stream.receive({ ...segment("asr-original", 1), stream_epoch: 2 }),
    ).rejects.toThrow();
    expect(stream.getOperations()).toEqual({ asr: null, tts: null });
  });

  it("rejects an event ID reused across stages or a public Operation rebound to either stage", async () => {
    const stream = await active();
    stream.tts.command(ttsCommand("start"));
    await stream.receive(start("tts-original"));
    await expect(
      stream.receive({ ...segment("asr-original"), event_id: "event-1" }),
    ).rejects.toThrow();
    await expect(stream.receive(segment("tts-original"))).rejects.toThrow();
    await stream.receive(segment("asr-original"));
    await expect(stream.receive(segment("another-asr", 3))).rejects.toThrow();
    expect(stream.getOperations()).toMatchObject({ asr: { id: "asr-original" } });
  });

  it("does not make either stage ready if one model or the resolved voice differs from REST", async () => {
    const { rest, handshake } = connection();
    for (const change of [
      { models: { ...rest.effective_configuration.models, asr: { id: "other", revision: "1" } } },
      { models: { ...rest.effective_configuration.models, tts: { id: "other", revision: "1" } } },
      { voice: { id: "other", revision: "1" } },
    ]) {
      const s = new DuplexStream(rest);
      await s.receive(created());
      const admitted = parseEvent("RealtimeEvent", handshake);
      if (admitted.type !== "nexus.session.ready") throw Error("Missing ready fixture");
      await expect(
        s.receive({
          ...admitted,
          effective_configuration: { ...admitted.effective_configuration, ...change },
        }),
      ).rejects.toThrow();
      expect(s.asr.getSnapshot().phase).toBe("awaiting");
      expect(s.tts.getSnapshot().phase).toBe("awaiting");
    }
  });

  it("observes both reserved Operations on abort before any media and validates the closing references", async () => {
    const stream = await active();
    await stream.receive(done("asr", 1));
    await stream.receive(done("tts", 2));
    await expect(stream.receive(terminal(cancelledStages.slice(0, 1)))).rejects.toThrow();
    await expect(
      stream.receive(terminal([cancelledStages[0], { ...cancelledStages[1], status: "failed" }])),
    ).rejects.toThrow();
    await stream.receive(terminal(cancelledStages));
    expect(stream.asr.getSnapshot()).toMatchObject({ phase: "closed", cleanup: "complete" });
    expect(stream.tts.getSnapshot()).toMatchObject({ phase: "closed", utterance: null });
    expect(stream.getOperations()).toMatchObject({
      asr: { id: "asr-original", done: { status: "cancelled" } },
      tts: { id: "tts-original", done: { status: "cancelled" } },
    });
  });

  it("sends a TTS cancellation and receives its terminal outcome while ASR stays active", async () => {
    const stream = await active();
    stream.tts.command(ttsCommand("start"));
    const sent: string[] = [];
    const cancel = ttsCommand("cancel");
    stream.tts.command(cancel, (wire) => sent.push(wire));
    stream.tts.command(cancel, (wire) => sent.push(wire));
    expect(sent).toEqual([JSON.stringify(cancel)]);
    expect(stream.tts.getSnapshot().utterance?.phase).toBe("cancelling");
    await stream.receive(done("tts", 1));
    expect(stream.asr.getSnapshot().phase).toBe("active");
    expect(stream.getOperations().asr?.done ?? null).toBeNull();
    expect(stream.tts.getSnapshot().utterance).toMatchObject({
      phase: "terminal",
      operationId: "tts-original",
      done: { status: "cancelled" },
    });
    expect(() =>
      stream.tts.command(ttsCommand("start", { utterance_id: "another-utterance" })),
    ).toThrow();
  });
});
