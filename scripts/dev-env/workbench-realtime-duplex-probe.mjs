/**
 * Browser duplex acceptance. The disposable PostgreSQL fixture invokes the default mode.
 * Live: node scripts/dev-env/workbench-realtime-duplex-probe.mjs --live
 *   --url <Workbench origin> --refs-json '<published duplex request>'
 *   --audio-file /path/to/owner-only-synthetic-speech.wav --spoken '<synthetic text>'
 */
import assert from "node:assert/strict";
import { constants } from "node:fs";
import { mkdtemp, open, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { parseArgs } from "node:util";
import { chromium, expect } from "@playwright/test";

const { values } = parseArgs({
  options: {
    live: { type: "boolean" },
    url: { type: "string" },
    "audio-file": { type: "string" },
    "refs-json": { type: "string" },
    spoken: { type: "string" },
    caption: { type: "string" },
  },
});
const live = values.live === true;
const origin = new URL(values.url);
const localHttp = live && origin.protocol === "http:" && origin.hostname === "127.0.0.1";
assert(
  origin.protocol === "https:" || localHttp,
  "Use HTTPS or the formal HTTP loopback Workbench",
);
assert(!origin.username && !origin.password && !origin.search && !origin.hash);
if (live) {
  assert.equal(origin.pathname, "/", "Supply the Workbench origin without a path");
  assert(values["audio-file"] && values.caption === undefined, "Live mode requires --audio-file");
} else {
  assert.equal(origin.hostname, "127.0.0.1");
  assert(values.caption && values["audio-file"] === undefined, "Fixture mode requires --caption");
}
const refs = JSON.parse(values["refs-json"]);
assert(values.spoken?.trim(), "Supply synthetic text with --spoken");
const directory = await mkdtemp(join(tmpdir(), "sn-duplex-microphone-"));
const captureFile = join(directory, "synthetic.wav");
let browser;

async function inputAudio() {
  if (live) {
    // Open once and copy into the private directory so Chromium uses the checked bytes.
    const file = await open(values["audio-file"], constants.O_RDONLY | constants.O_NOFOLLOW);
    try {
      const info = await file.stat();
      assert(
        info.isFile() && info.uid === process.getuid() && (info.mode & 0o077) === 0,
        "Synthetic speech must be a regular file accessible only to the current user",
      );
      assert(info.size >= 44 && info.size <= 20 * 1024 * 1024, "Invalid synthetic speech WAV size");
      const wav = Buffer.alloc(info.size);
      const { bytesRead } = await file.read(wav);
      assert.equal(bytesRead, info.size);
      assert(
        wav.toString("ascii", 0, 4) === "RIFF" && wav.toString("ascii", 8, 12) === "WAVE",
        "Supply a synthetic speech RIFF/WAVE file",
      );
      return wav;
    } finally {
      await file.close();
    }
  }

  // The isolated fixture uses a deterministic tone through Chromium's capture device.
  const rate = 48000;
  const wav = Buffer.alloc(44 + rate * 2);
  wav.write("RIFF", 0);
  wav.writeUInt32LE(wav.length - 8, 4);
  wav.write("WAVEfmt ", 8);
  wav.writeUInt32LE(16, 16);
  wav.writeUInt16LE(1, 20);
  wav.writeUInt16LE(1, 22);
  wav.writeUInt32LE(rate, 24);
  wav.writeUInt32LE(rate * 2, 28);
  wav.writeUInt16LE(2, 32);
  wav.writeUInt16LE(16, 34);
  wav.write("data", 36);
  wav.writeUInt32LE(rate * 2, 40);
  for (let i = 0; i < rate; i++)
    wav.writeInt16LE(Math.round(4096 * Math.sin((2 * Math.PI * 440 * i) / rate)), 44 + i * 2);
  return wav;
}

let cleanupSession;
try {
  await writeFile(captureFile, await inputAudio(), { mode: 0o600 });
  browser = await chromium.launch({
    headless: !live,
    args: [
      "--use-fake-device-for-media-stream",
      "--use-fake-ui-for-media-stream",
      `--use-file-for-fake-audio-capture=${captureFile}`,
    ],
  });
  const context = await browser.newContext({
    ignoreHTTPSErrors: !live, // Only the isolated fixture uses a disposable CA.
    permissions: ["microphone"],
    serviceWorkers: "block",
  });
  await context.addInitScript(() => {
    const media = { requests: 0, streams: [], contexts: [], sockets: [], rendered: 0, peak: 0 };
    window.__duplexProbe = media;
    const getUserMedia = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
    navigator.mediaDevices.getUserMedia = async (constraints) => {
      media.requests++;
      const stream = await getUserMedia(constraints);
      media.streams.push(stream);
      return stream;
    };
    for (const name of ["AudioContext", "WebSocket"]) {
      window[name] = new Proxy(window[name], {
        construct(target, argumentsList) {
          const instance = Reflect.construct(target, argumentsList);
          media[name === "AudioContext" ? "contexts" : "sockets"].push(instance);
          return instance;
        },
      });
    }
    window.AudioWorkletNode = new Proxy(window.AudioWorkletNode, {
      construct(target, argumentsList) {
        const node = Reflect.construct(target, argumentsList);
        if (argumentsList[1] === "speechnexus-pcm-playback") {
          const context = node.context;
          const analyser = context.createAnalyser();
          const signal = new Float32Array(analyser.fftSize);
          const connect = node.connect.bind(node);
          const measure = () => {
            analyser.getFloatTimeDomainData(signal);
            for (const sample of signal) media.peak = Math.max(media.peak, Math.abs(sample));
          };
          // Tap only a worklet the product connected to the actual output graph.
          node.connect = (destination, ...ports) => {
            const connection = connect(destination, ...ports);
            if (destination === context.destination) {
              connect(analyser);
              const observe = () => {
                if (context.state === "closed") return;
                measure();
                requestAnimationFrame(observe);
              };
              requestAnimationFrame(observe);
            }
            return connection;
          };
          node.port.addEventListener("message", ({ data }) => {
            if (data.kind === "consumed") {
              media.rendered = data.throughSample;
              measure();
            }
          });
        }
        return node;
      },
    });
  });

  const outside = [],
    pageErrors = [],
    sockets = [],
    sent = [],
    received = [],
    writes = [];
  await context.route("**/*", (route) => {
    const url = new URL(route.request().url());
    if (url.origin !== origin.origin) {
      outside.push(url.origin);
      return route.abort();
    }
    return route.continue();
  });
  const page = await context.newPage();
  const timeout = live ? 20000 : 8000;
  page.setDefaultTimeout(timeout);
  page.on("pageerror", () => pageErrors.push("Workbench JavaScript error"));
  let requestStartedAt;
  page.on("request", (request) => {
    const url = new URL(request.url());
    if (request.method() !== "POST") return;
    writes.push(url.pathname);
    if (url.origin === origin.origin && url.pathname === "/v1/nexus/realtime/sessions") {
      requestStartedAt ??= new Date().toISOString();
    }
  });
  let order = 0;
  const mark = () => ({ order: ++order, utc: new Date().toISOString(), ms: performance.now() });
  const observedAt = new WeakMap();
  const record = (frames, payload) => {
    try {
      const frame = JSON.parse(String(payload));
      assert.equal(typeof frame?.type, "string");
      observedAt.set(frame, mark());
      frames.push(frame);
    } catch {
      pageErrors.push("Invalid Workbench WebSocket event");
    }
  };
  page.on("websocket", (socket) => {
    sockets.push(socket);
    socket.on("framesent", ({ payload }) => record(sent, payload));
    socket.on("framereceived", ({ payload }) => record(received, payload));
  });
  const button = (name) => page.getByRole("button", { name, exact: true });
  const field = (name) => page.getByLabel(name, { exact: true });
  const mic = () => sent.filter((frame) => frame.type === "input_audio_buffer.append");
  const hasSignal = (frame) => Buffer.from(frame.audio, "base64").some((byte) => byte !== 0);
  const hasNonemptyMic = () => mic().some(hasSignal);
  const findFrame = async (frames, type, predicate = () => true) => {
    let frame;
    await expect
      .poll(
        () => {
          frame = frames.find((event) => event.type === type && predicate(event));
          return !!frame;
        },
        { message: `Expected ${type}`, timeout },
      )
      .toBe(true);
    return frame;
  };
  const after = (later, earlier) => observedAt.get(later).order > observedAt.get(earlier).order;
  const timing = (frame, start) => ({
    startedAt: observedAt.get(start).utc,
    at: observedAt.get(frame).utc,
    elapsedMs: Math.round((observedAt.get(frame).ms - observedAt.get(start).ms) * 10) / 10,
  });
  const mediaState = () =>
    page.evaluate(() => {
      const media = window.__duplexProbe;
      return {
        requested: media.requests,
        tracks: media.streams.flatMap((stream) =>
          stream.getTracks().map((track) => track.readyState),
        ),
        contexts: media.contexts.map((context) => context.state),
        rendered: media.rendered,
        peak: media.peak,
      };
    });

  const unopenedMedia = { requested: 0, tracks: [], contexts: [], rendered: 0, peak: 0 };
  const validatePcm = (chunk) => {
    assert(chunk.sample_count > 0, "Expected a complete PCM frame");
    assert.equal(Buffer.from(chunk.audio, "base64").length, chunk.sample_count * 2);
  };
  const outputOf = async (chunk) => {
    let media;
    await expect
      .poll(
        async () => {
          media = await mediaState();
          return media.rendered >= chunk.start_sample + chunk.sample_count && media.peak > 0;
        },
        {
          message: "Expected the complete first PCM frame and nonzero playback output",
          timeout: 3000,
        },
      )
      .toBe(true);
    return media;
  };
  await page.goto(new URL("/workbench", origin).href, { waitUntil: "networkidle" });
  assert.equal(new URL(page.url()).origin, origin.origin);
  await button("实时字幕").click();
  await expect(page.getByRole("region", { name: "实时字幕工作台" })).toBeVisible();
  assert.deepEqual(await mediaState(), unopenedMedia);
  assert.equal(writes.length, 0);
  await field("同时实时配音").check();
  for (const [label, value] of [
    ["会话预设编号", refs.profile.id],
    ["预设版本", refs.profile.revision],
    ["实时转写模型编号", refs.models.asr.id],
    ["模型版本", refs.models.asr.revision],
    ["实时配音模型编号", refs.models.tts.id],
    ["配音模型版本", refs.models.tts.revision],
    ["发布声音编号", refs.voice.id],
    ["声音版本", refs.voice.revision],
  ])
    await field(label).fill(value);
  const creating = page
    .waitForResponse(
      (response) =>
        new URL(response.url()).origin === origin.origin &&
        new URL(response.url()).pathname === "/v1/nexus/realtime/sessions" &&
        response.request().method() === "POST",
    )
    .then((response) => ({ response, at: mark().utc }));
  await button("创建实时会话").click();
  const { response: created, at: sessionCreatedAt } = await creating;
  const requestId = await created.headerValue("x-request-id");
  if (created.status() !== 201) {
    const response = await created.json().catch(() => undefined);
    const code = response?.error?.code;
    const error = typeof code === "string" && /^[a-z0-9_]{1,64}$/.test(code) ? ` ${code}` : "";
    const identity = requestId ? ` request=${requestId}` : "";
    throw new Error(`Workbench session create HTTP ${created.status()}${error}${identity}`);
  }
  const pcm24k = { encoding: "pcm_s16le", sample_rate_hz: 24000, channels: 1 };
  assert.deepEqual(created.request().postDataJSON(), {
    profile: refs.profile,
    models: refs.models,
    modalities: refs.modalities,
    voice: refs.voice,
    audio: { input: pcm24k, output: pcm24k },
  });
  const session = await created.json();
  const admission = {
    requestId,
    requestStartedAt,
    sessionId: session.id,
    sessionCreatedAt,
  };
  if (live) {
    cleanupSession = async () => {
      const abort = button("中止双工会话");
      if (await abort.isEnabled({ timeout: 1000 })) await abort.click({ timeout: 3000 });
    };
    assert(
      admission.requestStartedAt && admission.requestId,
      "The session creation must have a request timestamp and X-Request-ID",
    );
    console.log(JSON.stringify({ stage: "session-created", ...admission }));
  }
  await button("连接此会话").click();
  await expect(button("开启实时配音")).toBeEnabled();
  assert.equal(sockets.length, 1);
  const wire = new URL(sockets[0].url());
  assert.equal(wire.protocol, localHttp ? "ws:" : "wss:");
  assert.equal(wire.host, origin.host);
  assert.equal(wire.pathname, "/v1/realtime");
  assert.equal(wire.searchParams.get("session_id"), session.id);
  assert.deepEqual(await mediaState(), unopenedMedia);

  await button("开启实时配音").click();
  await field("配音文本").fill(values.spoken);
  await button("发送配音文本").click();
  await expect(button("结束配音输入")).toBeEnabled();
  await button("开始麦克风采集").click();
  await expect(page.getByTestId("asr-microphone-state")).toHaveText("采集中");
  const captions = page.getByRole("region", { name: "当前会话字幕" });
  if (live) {
    const firstMic = await findFrame(sent, "input_audio_buffer.append", hasSignal);
    const preview = await findFrame(
      received,
      "nexus.transcription.hypothesis",
      (frame) => frame.session_id === session.id && frame.text?.trim() && after(frame, firstMic),
    );
    const previewArticle = captions.getByRole("article").filter({
      has: page.getByRole("heading", { name: `语音段 ${preview.segment_id}`, exact: true }),
    });
    await expect(previewArticle.getByText("预览，仍可能整体替换", { exact: true })).toBeVisible();

    await button("结束配音输入").click();
    const finish = await findFrame(sent, "nexus.tts.finish_text");
    const chunk = await findFrame(
      received,
      "nexus.tts.audio.delta",
      (frame) => frame.session_id === session.id && frame.utterance_id === finish.utterance_id,
    );
    assert(after(chunk, finish));
    assert.equal(chunk.start_sample, 0);
    validatePcm(chunk);
    const voicedChunk = await findFrame(
      received,
      "nexus.tts.audio.delta",
      (frame) =>
        frame.session_id === session.id &&
        frame.operation_id === chunk.operation_id &&
        frame.utterance_id === chunk.utterance_id &&
        hasSignal(frame),
    );
    validatePcm(voicedChunk);
    assert.notEqual(preview.operation_id, chunk.operation_id);
    const playback = await outputOf(voicedChunk);
    assert.deepEqual(playback.tracks, ["live"]);
    assert.deepEqual(playback.contexts, ["running", "running"]);

    const terminal = (frame) => frame.type === "nexus.operation.done";
    assert(
      !received.some(
        (frame) =>
          terminal(frame) &&
          [preview.operation_id, chunk.operation_id].includes(frame.operation_id),
      ),
      "Both operations must still be active during duplex playback",
    );
    await button("取消本次配音").click({ timeout: 3000 });
    const cancel = await findFrame(
      sent,
      "nexus.tts.cancel",
      (frame) => frame.utterance_id === chunk.utterance_id,
    );
    assert(after(cancel, voicedChunk));
    const evidence = {
      ...admission,
      asrId: preview.operation_id,
      ttsId: chunk.operation_id,
      ttsUtteranceId: chunk.utterance_id,
      browserSocketProtocol: wire.protocol,
      firstAsrPreview: timing(preview, firstMic),
      firstCompletePcmFrame: timing(chunk, finish),
      firstPcmSamples: chunk.sample_count,
      firstNonzeroPcm: timing(voicedChunk, finish),
      playbackPeak: playback.peak,
      cancelEventId: cancel.event_id,
      cancelledAt: observedAt.get(cancel).utc,
    };
    console.log(JSON.stringify({ stage: "observed-media", ...evidence }));

    await button("清空当前音频缓冲").click();
    const clear = await findFrame(sent, "input_audio_buffer.clear", (frame) =>
      after(frame, cancel),
    );
    const clearAck = await findFrame(
      received,
      "nexus.input.ack",
      (frame) => frame.client_event_id === clear.event_id && frame.session_id === session.id,
    );
    const newMic = await findFrame(
      sent,
      "input_audio_buffer.append",
      (frame) => after(frame, clear) && hasSignal(frame),
    );
    const newAck = await findFrame(
      received,
      "nexus.input.ack",
      (frame) => frame.client_event_id === newMic.event_id && frame.session_id === session.id,
    );
    assert(newAck.accepted_through_sample > clearAck.accepted_through_sample);
    // Let the real ASR preview recognize the new segment before committing it.
    const newPreview = await findFrame(
      received,
      "nexus.transcription.hypothesis",
      (frame) =>
        frame.session_id === session.id &&
        frame.operation_id === preview.operation_id &&
        frame.segment_id !== preview.segment_id &&
        frame.text?.trim() &&
        frame.sample_span?.end >= newAck.accepted_through_sample &&
        after(frame, clear),
    );
    await button("提交当前语音段").click();
    const commit = await findFrame(sent, "input_audio_buffer.commit", (frame) =>
      after(frame, newPreview),
    );
    const segment = await findFrame(
      received,
      "nexus.transcription.segment_closed",
      (frame) => frame.client_event_id === commit.event_id && frame.session_id === session.id,
    );
    assert.equal(segment.operation_id, preview.operation_id);
    assert.equal(segment.segment_id, newPreview.segment_id);
    assert.equal(segment.sample_span.start, clearAck.accepted_through_sample);
    assert(segment.sample_span.end >= newAck.accepted_through_sample);
    const final = await findFrame(
      received,
      "conversation.item.input_audio_transcription.completed",
      (frame) =>
        frame.item_id === segment.item_id && frame.transcript?.trim() && after(frame, segment),
    );
    const article = captions.getByRole("article").filter({
      has: page.getByRole("heading", { name: `语音段 ${segment.segment_id}`, exact: true }),
    });
    await expect(article.getByText("正文已完成", { exact: true })).toBeVisible();
    assert(
      (await article.textContent()).includes(final.transcript),
      "Workbench must show the new final",
    );

    const done = await findFrame(
      received,
      "nexus.operation.done",
      (frame) => frame.operation_id === chunk.operation_id && frame.session_id === session.id,
    );
    assert(after(done, cancel));
    assert.equal(done.client_event_id, cancel.event_id);
    assert.equal(done.status, "cancelled");
    assert.equal(done.cleanup_state, "complete");
    await button("排空并关闭双工会话").click();
    const closed = await findFrame(
      received,
      "nexus.session.closed",
      (frame) => frame.session_id === session.id,
    );
    assert.equal(closed.cleanup_state, "complete");
    assert(
      closed.operations.some(
        (op) => op.operation_id === preview.operation_id && op.status === "succeeded",
      ),
    );
    cleanupSession = undefined;
    assert.equal(sockets.length, 1);
    assert.deepEqual(outside, []);
    assert.deepEqual(pageErrors, []);
    console.log(
      JSON.stringify({
        stage: "done",
        ...evidence,
        asrFinalAt: observedAt.get(final).utc,
        asrSegmentId: segment.segment_id,
        asrItemId: final.item_id,
        asrFinalChars: final.transcript.length,
        acceptedThroughSample: newAck.accepted_through_sample,
        ttsCancelledAt: observedAt.get(done).utc,
        sessionClosedAt: observedAt.get(closed).utc,
        socketCount: sockets.length,
      }),
    );
  } else {
    await expect.poll(hasNonemptyMic).toBe(true);
    await button("提交当前语音段").click();
    await button("结束配音输入").click();

    const first = (type) => received.find((frame) => frame.type === type);
    await expect.poll(() => !!first("nexus.transcription.hypothesis")).toBe(true);
    await expect.poll(() => first("nexus.tts.audio.delta")?.sample_count ?? 0).toBeGreaterThan(0);
    const preview = first("nexus.transcription.hypothesis");
    const chunk = first("nexus.tts.audio.delta");
    validatePcm(chunk);
    assert(hasSignal(chunk));
    assert.notEqual(preview.operation_id, chunk.operation_id);
    assert(preview.text.trim());
    await expect(captions.getByText(preview.text, { exact: true })).toBeVisible();
    await expect(captions.getByText("预览，仍可能整体替换", { exact: true })).toBeVisible();
    const observed = await outputOf(chunk);
    assert.deepEqual(observed.tracks, ["live"]);
    assert.equal(observed.requested, 1);
    assert.deepEqual(observed.contexts, ["running", "running"]);
    console.log(
      JSON.stringify({
        stage: "observed-media",
        sessionId: session.id,
        asrId: preview.operation_id,
        ttsId: chunk.operation_id,
      }),
    );

    await expect(captions.getByText("正文已完成", { exact: true })).toBeVisible();
    await expect(captions.getByText(values.caption, { exact: true })).toBeVisible();
    const beforeStop = mic().length;
    await button("停止本地播放").click();
    await expect.poll(async () => (await mediaState()).contexts).toEqual(["closed", "running"]);
    await expect.poll(() => mic().length).toBeGreaterThan(beforeStop);
    assert.equal(sent.filter((frame) => frame.type === "nexus.tts.cancel").length, 0);
    assert.equal(sockets.length, 1);
    assert.deepEqual(writes, ["/v1/nexus/realtime/sessions"]);

    // Force a transport disconnect on the original Chromium socket. Offline blocks the
    // controller's best-effort HTTP abort so the server observes the disconnect itself.
    await context.setOffline(true);
    await page.evaluate(() => window.__duplexProbe.sockets[0].close());
    await expect(page.getByText("存在输入或连接缺口", { exact: true })).toBeVisible();
    await expect.poll(async () => (await mediaState()).tracks).toEqual(["ended"]);
    await expect.poll(async () => (await mediaState()).contexts).toEqual(["closed", "closed"]);
    await expect(captions.getByText(values.caption, { exact: true })).toBeVisible();
    assert.equal(sockets.length, 1);
    assert.deepEqual(outside, []);
    assert.deepEqual(pageErrors, []);
    console.log(
      JSON.stringify({
        stage: "done",
        sessionId: session.id,
        socketCount: sockets.length,
        microphoneFrames: mic().length,
        renderedSamples: observed.rendered,
        captionChars: values.caption.length,
        stoppedTrack: true,
        stoppedContexts: true,
      }),
    );
  }
} finally {
  try {
    try {
      await cleanupSession?.();
    } catch {
      console.error(
        "Could not confirm browser abort; reconcile the reported session in the original ledger.",
      );
    }
    await browser?.close();
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
}
