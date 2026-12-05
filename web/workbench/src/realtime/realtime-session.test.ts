import { parse as parseEvent } from "@speechnexus/contracts/realtime-events";
import { describe, expect, it, vi } from "vitest";
import { RealtimeController, type RealtimeSocket } from "./realtime-session";
import { RealtimeJournal, realtimeJournalKey } from "./realtime-journal";
import { request, session, storage, created, ready, event } from "./realtime-fixtures";
import type { MicrophoneCaptureOptions } from "../media/microphone-capture";
import { CaptureError } from "../media/microphone-capture";
import type { RealtimeClient } from "./realtime-client";

class Socket extends EventTarget implements RealtimeSocket {
  readyState = 1;
  bufferedAmount = 0;
  sent: unknown[] = [];
  send(value: string) {
    this.sent.push(JSON.parse(value));
  }
  close = vi.fn(() => {
    this.readyState = 3;
    this.dispatchEvent(new Event("close"));
  });
  message(value: unknown) {
    this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(value) }));
  }
}
function deferred<T>() {
  let resolve!: (v: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((r, no) => {
    resolve = r;
    reject = no;
  });
  return { promise, resolve, reject };
}
function fixture(closing?: Promise<void>) {
  const s = storage(),
    socket = new Socket();
  const client = {
    create: vi.fn<RealtimeClient["create"]>().mockResolvedValue(session()),
    current: vi.fn<RealtimeClient["current"]>().mockResolvedValue(session()),
    cancel: vi
      .fn<RealtimeClient["cancel"]>()
      .mockResolvedValue({ ...session(), status: "draining", cleanup_state: "pending" }),
  };
  const ending = deferred<void>(),
    done = deferred<void>(),
    stop = vi.fn(() => {
      ending.resolve();
      if (!closing) done.resolve();
      return closing ?? done.promise;
    });
  let options: MicrophoneCaptureOptions | undefined;
  const capture = vi.fn((o: MicrophoneCaptureOptions) => {
    options = o;
    return Promise.resolve({
      token: "capture-demo",
      sampleRate: 24000,
      stopping: ending.promise,
      closed: closing ?? done.promise,
      stop,
      snapshot: { state: "running" as const, reason: undefined },
    });
  });
  const c = new RealtimeController(client, new RealtimeJournal(s), {
    socket: () => socket,
    capture,
  });
  return {
    s,
    socket,
    client,
    c,
    capture,
    stop,
    closed: closing ?? done.promise,
    stopping: ending.promise,
    interrupt: () => ending.resolve(),
    get options() {
      return options;
    },
  };
}
const flush = async () => {
  for (let i = 0; i < 8; i++) await Promise.resolve();
};
async function connected(closing?: Promise<void>) {
  const f = fixture(closing);
  await f.c.create(request());
  await f.c.connect();
  f.socket.message(created());
  f.socket.message(ready());
  return f;
}
describe("realtime session original intent and media ownership", () => {
  it("does not submit another cancellation on page suspension after authoritative remote release", async () => {
    const f = await connected();
    await f.c.startCapture();
    await f.c.close("abort");
    f.client.current.mockResolvedValue({
      ...session(),
      status: "closed",
      cleanup_state: "complete",
      connection_url: null,
      closed_at: new Date().toISOString(),
    });
    await f.c.refresh();
    f.c.suspend();
    await flush();
    expect(f.client.cancel).toHaveBeenCalledTimes(1);
    expect(f.c.getSnapshot().record.pending).toBeNull();
    f.c.dispose();
  });
  it("keeps explicit input selection local and passes it only to the capture owner", async () => {
    const f = fixture();
    await f.c.selectInputDevice("private-device-one");
    expect(f.capture).not.toHaveBeenCalled();
    expect(f.client.create).not.toHaveBeenCalled();
    await f.c.create(request());
    await f.c.connect();
    f.socket.message(created());
    f.socket.message(ready());
    await f.c.startCapture();
    expect(f.options?.deviceId).toBe("private-device-one");
    expect(f.client.create.mock.calls[0]?.[0]).toEqual(request());
    expect(JSON.stringify(new RealtimeJournal(f.s).load())).not.toContain("private-device-one");
    const reloaded = new RealtimeController(f.client, new RealtimeJournal(f.s));
    expect(reloaded.getSnapshot().inputDeviceId).toBeNull();
    reloaded.dispose();
    f.c.dispose();
  });
  it("switches an active input through a gap and new session after both releases", async () => {
    const closing = deferred<void>();
    const f = await connected(closing.promise);
    f.socket.message({
      type: "conversation.item.input_audio_transcription.completed",
      event_id: "final",
      item_id: "item",
      content_index: 0,
      transcript: "保留正文",
      usage: { type: "duration", seconds: 0.1 },
    });
    await flush();
    await f.c.startCapture();
    await f.c.selectInputDevice("private-device-two");
    expect(f.options?.signal?.aborted).toBe(true);
    expect(f.c.getSnapshot()).toMatchObject({
      inputDeviceId: "private-device-two",
      microphone: "stopping",
      stream: { phase: "disconnected" },
    });
    expect(f.c.getSnapshot().stream?.gaps.some((g) => g.reason === "input_device_changed")).toBe(
      true,
    );
    expect(f.c.getSnapshot().record.captions[0]?.text).toBe("保留正文");
    expect(f.client.cancel.mock.calls[0]?.slice(0, 2)).toEqual(["session-demo", "abort"]);
    await f.c.startCapture();
    expect(f.capture).toHaveBeenCalledTimes(1);
    f.client.current.mockResolvedValue({
      ...session(),
      status: "closed",
      cleanup_state: "complete",
      connection_url: null,
      closed_at: new Date().toISOString(),
    });
    await f.c.refresh();
    await f.c.create(request());
    expect(f.client.create).toHaveBeenCalledTimes(1);
    closing.resolve();
    await flush();
    await f.c.create(request());
    expect(f.client.create).toHaveBeenCalledTimes(2);
    expect(f.c.getSnapshot().inputDeviceId).toBe("private-device-two");
    expect(f.c.getSnapshot().record.captions[0]?.text).toBe("保留正文");
    expect(f.stop).toHaveBeenCalledTimes(1);
    f.c.dispose();
  });
  it("does not interrupt for unchanged selection and ignores selection during unknown submission", async () => {
    const f = await connected();
    await f.c.startCapture();
    await f.c.selectInputDevice(null);
    expect(f.socket.close).not.toHaveBeenCalled();
    f.client.cancel.mockRejectedValueOnce(Error("unknown synthetic reply"));
    await f.c.close("abort");
    await f.c.selectInputDevice("must-not-apply");
    expect(f.c.getSnapshot().inputDeviceId).toBeNull();
    expect(f.c.getSnapshot().record.pending?.kind).toBe("cancel");
    f.c.dispose();
  });
  it("switches while permission is pending without adopting the old device into the new input", async () => {
    const f = await connected();
    const opening = deferred<Awaited<ReturnType<typeof f.capture>>>();
    f.capture.mockReturnValueOnce(opening.promise);
    const starting = f.c.startCapture();
    await f.c.selectInputDevice("next-device");
    expect(f.c.getSnapshot().microphone).toBe("stopping");
    opening.resolve({
      token: "late",
      sampleRate: 24000,
      stopping: f.stopping,
      closed: f.closed,
      stop: f.stop,
      snapshot: { state: "running", reason: undefined },
    });
    await starting;
    expect(f.stop).toHaveBeenCalledTimes(1);
    expect(f.c.getSnapshot()).toMatchObject({
      inputDeviceId: "next-device",
      microphone: "idle",
      stream: { phase: "disconnected" },
    });
    expect(f.capture).toHaveBeenCalledTimes(1);
    f.c.dispose();
  });
  it("observes a native interruption before its asynchronous resource release completes", async () => {
    const closing = deferred<void>();
    const f = await connected(closing.promise);
    await f.c.startCapture();
    f.interrupt();
    await flush();
    expect.soft(f.c.getSnapshot().microphone).toBe("stopping");
    expect.soft(f.client.cancel).toHaveBeenCalledTimes(1);
    closing.reject(new CaptureError("capture_cleanup_failed"));
    await flush();
    expect(f.c.getSnapshot()).toMatchObject({ microphone: "failed", problem: "capture_cleanup" });
    f.c.dispose();
  });
  it("retains initialization cleanup failure even after its generation was cancelled", async () => {
    const f = await connected();
    const opening = deferred<Awaited<ReturnType<typeof f.capture>>>();
    f.capture.mockReturnValueOnce(opening.promise);
    const starting = f.c.startCapture();
    await f.c.close("abort");
    expect(f.c.getSnapshot().microphone).toBe("stopping");
    opening.reject(new CaptureError("capture_cleanup_failed"));
    await starting;
    await f.c.refresh();
    expect(f.c.getSnapshot()).toMatchObject({ microphone: "failed", problem: "capture_cleanup" });
    expect(f.capture).toHaveBeenCalledTimes(1);
    f.c.dispose();
  });
  it("retains a late acquired device until its own close confirmation", async () => {
    const closing = deferred<void>();
    const f = await connected(closing.promise);
    const opening = deferred<Awaited<ReturnType<typeof f.capture>>>();
    f.capture.mockReturnValueOnce(opening.promise);
    const starting = f.c.startCapture();
    await f.c.close("abort");
    f.client.current.mockResolvedValue({
      ...session(),
      status: "closed",
      cleanup_state: "complete",
      connection_url: null,
      closed_at: new Date().toISOString(),
    });
    await f.c.refresh();
    await f.c.create(request());
    expect(f.client.create).toHaveBeenCalledTimes(1);
    opening.resolve({
      token: "late",
      sampleRate: 24000,
      stopping: f.stopping,
      closed: closing.promise,
      stop: f.stop,
      snapshot: { state: "running", reason: undefined },
    });
    await flush();
    expect(f.stop).toHaveBeenCalledTimes(1);
    expect(f.c.getSnapshot().microphone).toBe("stopping");
    await f.c.create(request());
    expect(f.client.create).toHaveBeenCalledTimes(1);
    closing.resolve();
    await starting;
    expect(f.c.getSnapshot().microphone).toBe("idle");
    await f.c.create(request());
    expect(f.client.create).toHaveBeenCalledTimes(2);
    f.c.dispose();
  });
  it.each(["resolve", "reject"] as const)(
    "retains capture ownership until local cleanup %s despite remote completion",
    async (outcome) => {
      const closing = deferred<void>();
      const f = await connected(closing.promise);
      await f.c.startCapture();
      const complete = {
        ...session(),
        status: "closed" as const,
        cleanup_state: "complete" as const,
        connection_url: null,
        closed_at: new Date().toISOString(),
      };
      f.client.current.mockResolvedValue(complete);
      await f.c.close("abort");
      await f.c.refresh();
      expect.soft(f.c.getSnapshot().microphone).toBe("stopping");
      await f.c.create(request());
      expect.soft(f.client.create).toHaveBeenCalledTimes(1);
      if (outcome === "resolve") {
        closing.resolve();
        await vi.waitFor(() => expect(f.c.getSnapshot().microphone).toBe("idle"));
        await f.c.create(request());
        expect(f.client.create).toHaveBeenCalledTimes(2);
      } else {
        closing.reject(Error("synthetic close failure"));
        await vi.waitFor(() => expect(f.c.getSnapshot().microphone).toBe("failed"));
        await f.c.refresh();
        await f.c.create(request());
        expect(f.client.create).toHaveBeenCalledTimes(1);
        expect(f.c.getSnapshot().problem).toBe("capture_cleanup");
      }
      expect(f.stop).toHaveBeenCalledTimes(1);
      expect(f.client.cancel).toHaveBeenCalledTimes(1);
      f.c.dispose();
    },
  );
  it("I1 ignores queued or repeated empty commits without aborting accepted work", async () => {
    const f = await connected();
    await f.c.startCapture();
    const frame = (startSample: number) => ({
      token: "capture-demo",
      sampleRate: 24000,
      startSample,
      samples: new Float32Array(2400),
    });
    await f.options!.onFrame(frame(0), new AbortController().signal);
    await Promise.all([f.c.commit(), f.c.commit()]);
    await f.c.commit();
    expect(
      f.socket.sent.filter((e) => (e as { type: string }).type === "input_audio_buffer.commit"),
    ).toHaveLength(1);
    expect(f.client.cancel).not.toHaveBeenCalled();
    expect(f.c.getSnapshot().stream).toMatchObject({ phase: "active", uncommitted: 0 });
    await f.options!.onFrame(frame(2400), new AbortController().signal);
    await f.c.commit();
    expect(
      f.socket.sent.filter((e) => (e as { type: string }).type === "input_audio_buffer.commit"),
    ).toHaveLength(2);
    expect(f.client.cancel).not.toHaveBeenCalled();
    f.c.dispose();
  });
  it("serializes commit and clear over the same locally buffered input", async () => {
    const f = await connected();
    await f.c.startCapture();
    await f.c.clearAudioBuffer();
    expect(f.socket.sent).toHaveLength(0);
    const frame = (startSample: number) =>
      f.options!.onFrame(
        { token: "capture-demo", sampleRate: 24000, startSample, samples: new Float32Array(2400) },
        new AbortController().signal,
      );
    await frame(0);
    await Promise.all([f.c.clearAudioBuffer(), f.c.clearAudioBuffer(), f.c.commit()]);
    expect(f.socket.sent).toHaveLength(2);
    const cleared = parseEvent("RealtimeEvent", f.socket.sent[1]);
    expect(cleared.type).toBe("input_audio_buffer.clear");
    expect(cleared.event_id).toBeTypeOf("string");
    expect(f.c.getSnapshot().stream).toMatchObject({ phase: "active", sent: 2400, uncommitted: 0 });
    await frame(2400);
    await f.c.commit();
    expect(f.socket.sent.at(-1)).toMatchObject({ type: "input_audio_buffer.commit" });
    expect(f.client.cancel).not.toHaveBeenCalled();
    f.c.dispose();
  });
  it("I2 orders final drafts by committed input despite reversed finals, empty text and duplicates", async () => {
    const f = await connected();
    f.socket.message({
      type: "input_audio_buffer.committed",
      event_id: "commit-first",
      item_id: "item-first",
      previous_item_id: null,
    });
    f.socket.message({
      type: "input_audio_buffer.committed",
      event_id: "commit-second",
      item_id: "item-second",
      previous_item_id: "item-first",
    });
    const second = {
      type: "conversation.item.input_audio_transcription.completed",
      event_id: "final-second",
      item_id: "item-second",
      content_index: 0,
      transcript: "第二句",
      usage: { type: "duration", seconds: 0.1 },
    };
    f.socket.message(second);
    f.socket.message({ ...second, event_id: "final-first", item_id: "item-first", transcript: "" });
    f.socket.message(second);
    expect(f.c.getSnapshot().record.captions.map((c) => [c.itemId, c.text])).toEqual([
      ["item-first", ""],
      ["item-second", "第二句"],
    ]);
    expect(new RealtimeJournal(f.s).load().captions).toEqual(f.c.getSnapshot().record.captions);
    f.c.dispose();
  });
  it("I3 journals a distinct abort after accepted drain and replays its original key", async () => {
    const f = await connected();
    await f.c.close("drain");
    const drainKey = f.client.cancel.mock.calls[0]![2];
    f.client.cancel.mockRejectedValueOnce(Error("lost-abort-reply"));
    await f.c.close("abort");
    expect(f.client.cancel.mock.calls.map((c) => c[1])).toEqual(["drain", "abort"]);
    const pending = f.c.getSnapshot().record.pending!;
    expect(pending).toMatchObject({ kind: "cancel", mode: "abort" });
    expect(pending.key).not.toBe(drainKey);
    await f.c.replay();
    expect(f.client.cancel.mock.calls[2]![2]).toBe(pending.key);
    expect(f.c.getSnapshot().record.session?.cleanup_state).toBe("pending");
    f.c.dispose();
  });
  it("I3 never replaces an unknown drain with a new abort intent", async () => {
    const f = await connected();
    f.client.cancel.mockRejectedValueOnce(Error("lost-drain-reply"));
    await f.c.close("drain");
    const pending = f.c.getSnapshot().record.pending;
    await f.c.close("abort");
    expect(f.c.getSnapshot().record.pending).toEqual(pending);
    expect(f.client.cancel).toHaveBeenCalledTimes(1);
    f.c.dispose();
  });
  it("keeps accepted creation in memory after ack quota failure and recovers only on explicit storage retry", async () => {
    const f = fixture(),
      save = f.s.setItem;
    let calls = 0;
    f.s.setItem = (k, v) => {
      if (++calls === 3) throw Error("quota");
      save(k, v);
    };
    await f.c.create(request());
    expect(f.c.getSnapshot()).toMatchObject({
      blocked: true,
      problem: "storage",
      record: { session: { id: "session-demo" }, pending: null },
    });
    expect(new RealtimeJournal(f.s).load().pending?.kind).toBe("create");
    await f.c.connect();
    expect(f.client.current).not.toHaveBeenCalled();
    f.c.retryStorage();
    expect(f.c.getSnapshot().blocked).toBe(false);
    expect(new RealtimeJournal(f.s).load().pending).toBeNull();
    expect(f.client.create).toHaveBeenCalledOnce();
  });
  it("stops input and preserves final in memory on quota failure while navigating", async () => {
    const f = await connected();
    const save = f.s.setItem;
    f.s.setItem = () => {
      throw Error("quota");
    };
    f.socket.message({
      type: "conversation.item.input_audio_transcription.completed",
      event_id: "final-quota",
      item_id: "item-quota",
      content_index: 0,
      transcript: "精确保留 🗣️",
      usage: { type: "duration", seconds: 0.1 },
    });
    expect(f.c.getSnapshot()).toMatchObject({
      blocked: true,
      record: { captions: [{ text: "精确保留 🗣️" }] },
    });
    f.c.setActive(false);
    f.c.setActive(true);
    expect(f.c.getSnapshot().record.captions[0]?.text).toBe("精确保留 🗣️");
    expect(f.client.cancel).not.toHaveBeenCalled();
    f.s.setItem = save;
    f.c.retryStorage();
    expect(new RealtimeJournal(f.s).load().captions[0]?.text).toBe("精确保留 🗣️");
    f.c.dispose();
  });
  it("does not publish a delayed GET after dispose", async () => {
    const f = fixture();
    await f.c.create(request());
    const pending = deferred<ReturnType<typeof session>>();
    f.client.current.mockReturnValueOnce(pending.promise);
    const reading = f.c.refresh();
    f.c.dispose();
    const before = f.c.getSnapshot();
    pending.resolve(session());
    await reading;
    expect(f.c.getSnapshot()).toBe(before);
  });
  it("fails closed without sending to an overfull socket", async () => {
    const f = await connected();
    await f.c.startCapture();
    f.socket.bufferedAmount = 400000;
    await expect(
      f.options!.onFrame(
        {
          token: "capture-demo",
          sampleRate: 24000,
          startSample: 0,
          samples: new Float32Array(2400),
        },
        new AbortController().signal,
      ),
    ).rejects.toThrow();
    expect(f.socket.sent).toHaveLength(0);
    await f.c.close("abort");
    expect(f.c.getSnapshot().stream).toMatchObject({
      sent: 0,
      accepted: 0,
      credit: 24000,
      uncommitted: 0,
    });
    f.c.dispose();
  });
  it("keeps the actual sent watermark when socket.send throws before enqueueing", async () => {
    const f = await connected();
    await f.c.startCapture();
    vi.spyOn(f.socket, "send").mockImplementationOnce(() => {
      throw new Error("synthetic send failure");
    });
    await expect(
      f.options!.onFrame(
        {
          token: "capture-demo",
          sampleRate: 24000,
          startSample: 0,
          samples: new Float32Array(2400),
        },
        new AbortController().signal,
      ),
    ).rejects.toThrow();
    expect(f.socket.sent).toHaveLength(0);
    await f.c.close("abort");
    expect(f.c.getSnapshot().stream).toMatchObject({
      sent: 0,
      accepted: 0,
      credit: 24000,
      uncommitted: 0,
    });
    expect(
      f.c.getSnapshot().stream?.gaps.every((gap) => gap.span === null || gap.span.end === 0),
    ).toBe(true);
    f.c.dispose();
  });
  it("stops the microphone but keeps the socket for drain results and pending cleanup", async () => {
    const f = await connected();
    await f.c.startCapture();
    await f.c.close("drain");
    expect(f.stop).toHaveBeenCalledOnce();
    expect(f.socket.close).not.toHaveBeenCalled();
    expect(f.client.cancel).toHaveBeenCalledWith("session-demo", "drain", expect.any(String));
    await f.c.startCapture();
    expect(f.capture).toHaveBeenCalledTimes(1);
    expect(f.c.getSnapshot().stream?.phase).toBe("draining");
    f.c.dispose();
  });
  it.each(["acknowledged", "pending"])(
    "preserves the %s drain when the server closes the socket",
    async (state) => {
      const f = await connected();
      const reply = deferred<Awaited<ReturnType<RealtimeClient["cancel"]>>>();
      f.client.cancel.mockReturnValueOnce(reply.promise);
      const closing = f.c.close("drain");
      const pending = f.c.getSnapshot().record.pending;
      expect(pending).toMatchObject({ kind: "cancel", mode: "drain" });
      const receipt = { ...session(), status: "draining", cleanup_state: "pending" } as const;
      if (state === "acknowledged") {
        reply.resolve(receipt);
        await closing;
        expect(f.c.getSnapshot().record.session?.status).toBe("draining");
      }
      f.client.current.mockResolvedValue({
        ...session(),
        status: "closed",
        cleanup_state: "complete",
        connection_url: null,
        closed_at: new Date().toISOString(),
      });
      f.socket.close();
      if (state === "pending") {
        expect(f.c.getSnapshot().record.pending).toEqual(pending);
        expect(f.client.current).toHaveBeenCalledTimes(1);
        reply.resolve(receipt);
        await closing;
      }
      await flush();
      expect(f.client.cancel.mock.calls.map((call) => call[1])).toEqual(["drain"]);
      expect(f.client.current).toHaveBeenCalledTimes(2);
      expect(f.c.getSnapshot()).toMatchObject({
        record: { pending: null },
        current: { status: "closed", cleanup_state: "complete" },
        stream: { phase: "disconnected" },
      });
      f.c.dispose();
    },
  );
  it("still aborts when the socket closes without an existing drain intent", async () => {
    const f = await connected();
    f.socket.close();
    await flush();
    expect(f.client.cancel).toHaveBeenCalledExactlyOnceWith(
      "session-demo",
      "abort",
      expect.any(String),
    );
    expect(f.c.getSnapshot().stream?.phase).toBe("disconnected");
    f.c.dispose();
  });
  it("persists before every create/replay and blocks changed recovery state", async () => {
    const f = fixture();
    f.client.create.mockRejectedValue(Error("lost committed reply"));
    await f.c.create(request());
    const pending = f.c.getSnapshot().record.pending;
    expect(pending?.kind).toBe("create");
    f.s.setItem(realtimeJournalKey, "corrupt");
    await f.c.replay();
    expect(f.client.create).toHaveBeenCalledTimes(1);
    expect(f.c.getSnapshot()).toMatchObject({
      blocked: true,
      problem: "storage",
      record: { pending },
    });
  });
  it("reuses original create/cancel keys after an unknown outcome, never declares cleanup", async () => {
    const f = fixture();
    f.client.create.mockRejectedValueOnce(Error("lost"));
    await f.c.create(request());
    const original = f.c.getSnapshot().record.pending!;
    await f.c.replay();
    expect(f.client.create.mock.calls.map((x) => x[1])).toEqual([original.key, original.key]);
    f.client.cancel.mockRejectedValueOnce(Error("lost"));
    await f.c.close("abort");
    const cancel = f.c.getSnapshot().record.pending!;
    await f.c.replay();
    expect(f.client.cancel.mock.calls.map((x) => x[2])).toEqual([cancel.key, cancel.key]);
    expect(f.c.getSnapshot().record.session?.cleanup_state).toBe("pending");
    expect(f.c.getSnapshot().current).toBeNull();
  });
  it("requires admission before capture; sends only bounded frames and stops on navigation", async () => {
    const f = fixture();
    await f.c.create(request());
    await f.c.connect();
    await f.c.startCapture();
    expect(f.capture).not.toHaveBeenCalled();
    f.socket.message(created());
    f.socket.message(ready());
    await f.c.startCapture();
    expect(f.capture).toHaveBeenCalledOnce();
    await f.options!.onFrame(
      { token: "capture-demo", sampleRate: 24000, startSample: 0, samples: new Float32Array(2400) },
      new AbortController().signal,
    );
    expect(f.socket.sent[0]).toMatchObject({ type: "input_audio_buffer.append" });
    expect(f.c.getSnapshot().stream?.sent).toBe(2400);
    f.c.setActive(false);
    await flush();
    expect(f.stop).toHaveBeenCalledOnce();
    expect(f.socket.close).toHaveBeenCalled();
    expect(f.client.cancel).toHaveBeenCalledOnce();
    expect(f.c.getSnapshot().stream?.phase).toBe("disconnected");
    const n = f.socket.sent.length;
    await expect(
      f.options!.onFrame(
        {
          token: "capture-demo",
          sampleRate: 24000,
          startSample: 2400,
          samples: new Float32Array(2400),
        },
        new AbortController().signal,
      ),
    ).rejects.toThrow();
    expect(f.socket.sent).toHaveLength(n);
  });
  it("stops late capture ownership after dispose and ignores late reads", async () => {
    const f = await connected(),
      late = deferred<Awaited<ReturnType<typeof f.capture>>>();
    f.capture.mockReturnValue(late.promise);
    const starting = f.c.startCapture();
    f.c.dispose();
    late.resolve({
      token: "late",
      sampleRate: 24000,
      stopping: f.stopping,
      closed: f.closed,
      stop: f.stop,
      snapshot: { state: "running", reason: undefined },
    });
    await starting;
    expect(f.stop).toHaveBeenCalledOnce();
    const snapshot = f.c.getSnapshot();
    await flush();
    expect(f.c.getSnapshot()).toBe(snapshot);
  });
  it("persists final including empty text; required failure doesn't erase it and bad epoch disconnects", async () => {
    const f = await connected();
    f.socket.message(
      event(
        "nexus.transcription.hypothesis",
        {
          operation_id: "operation-demo",
          segment_id: "segment-demo",
          item_id: "item-demo",
          revision: 1,
          text: "replace me",
          sample_span: { start: 0, end: 2400 },
        },
        2,
      ),
    );
    f.socket.message({
      type: "conversation.item.input_audio_transcription.completed",
      event_id: "final-demo",
      item_id: "item-demo",
      content_index: 0,
      transcript: "",
      usage: { type: "duration", seconds: 0.1 },
    });
    f.socket.message(
      event(
        "nexus.operation.done",
        {
          operation_id: "operation-demo",
          kind: "asr",
          status: "failed",
          cleanup_state: "quarantined",
          reason: "required_auxiliary_failed",
        },
        3,
      ),
    );
    expect(new RealtimeJournal(f.s).load().captions).toEqual([
      { sessionId: "session-demo", itemId: "item-demo", text: "" },
    ]);
    expect(f.c.getSnapshot().stream?.segments[0]?.operation?.status).toBe("failed");
    f.socket.message({
      ...event("nexus.session.gap", { reason: "epoch_change" }, 4),
      stream_epoch: 2,
    });
    await flush();
    expect(f.c.getSnapshot().stream?.phase).toBe("disconnected");
    expect(f.client.cancel).toHaveBeenCalledOnce();
    expect(f.c.getSnapshot().problem).toBe("protocol");
  });
  it("does not connect or request a device when restored from storage", async () => {
    const f = await connected(),
      socket = vi.fn(() => new Socket()),
      capture = vi.fn(f.capture);
    new RealtimeController(f.client, new RealtimeJournal(f.s), { socket, capture });
    expect(socket).not.toHaveBeenCalled();
    expect(capture).not.toHaveBeenCalled();
  });
});
