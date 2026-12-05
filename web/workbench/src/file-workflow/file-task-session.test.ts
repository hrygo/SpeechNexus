// @vitest-environment node
import { describe, expect, it, vi } from "vitest";
import { FileTaskSession, FOLLOW_DEADLINE_MS } from "./file-task-session";
import { SpeechFileClient } from "./speech-file-client";
import { createDemoTransport } from "./dev/demo-transport";
import fixtures from "../../../../tests/fixtures/contracts/file-workflow.json";

async function waitFor(predicate: () => boolean, timeoutMs = 5_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  throw new Error("condition did not hold before the timeout");
}

/**
 * The demo transport advances its Job to `succeeded` as a side effect of opening the event
 * stream, so the case under test must own whether the automatic follow (#1367) may open it.
 * Blocking it deterministically leaves the manual paths (refresh/reconnect/cancel) isolated.
 */
function eventsSwitchable(
  fetch: typeof globalThis.fetch,
  state: { blocked: boolean },
): typeof globalThis.fetch {
  return async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    if (state.blocked && new URL(request.url).pathname.endsWith("/events"))
      return new Response("unsupported", { status: 501 });
    return fetch(request);
  };
}

function fixture(scenario: Parameters<typeof createDemoTransport>[0] = "success") {
  const transport = createDemoTransport(scenario);
  const session = new FileTaskSession(new SpeechFileClient("http://127.0.0.1", transport.fetch));
  const file = new File([new Uint8Array([1, 2, 3])], "synthetic.wav");
  return { session, transport, file };
}

describe("file task recovery", () => {
  it("replays the frozen create payload even after the asset view changes", async () => {
    const transport = createDemoTransport("create-unknown");
    const bodies: string[] = [];
    const client = new SpeechFileClient("http://127.0.0.1", async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      if (new URL(request.url).pathname === "/v1/nexus/assets/asset-demo") {
        const value = fixtures.examples.find((item) => item.id === "ready-audio")!.value;
        return Response.json({ ...value, status: "expired" });
      }
      if (new URL(request.url).pathname === "/v1/nexus/jobs")
        bodies.push(await request.clone().text());
      return transport.fetch(request);
    });
    const session = new FileTaskSession(client);
    await session.start(new File(["synthetic"], "synthetic.wav"), "asr-quality");
    await session.refresh();
    expect(session.getSnapshot().asset?.status).toBe("expired");
    await session.replay();
    expect(bodies).toHaveLength(2);
    expect(bodies[1]).toBe(bodies[0]);
    expect(session.getSnapshot().job?.id).toBe("job-demo");
    session.dispose();
  });

  it("retains recovery identity and queries the original operation without creating another job", async () => {
    const transport = createDemoTransport("success");
    let creates = 0;
    let operationReads = 0;
    const client = new SpeechFileClient("http://127.0.0.1", async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      const path = new URL(request.url).pathname;
      if (path === "/v1/nexus/jobs") {
        creates++;
        return Response.json(
          fixtures.examples.find((item) => item.id === "recover-operation")!.value,
          { status: 409 },
        );
      }
      if (path === "/v1/nexus/operations/op-demo") {
        operationReads++;
        return Response.json(fixtures.examples.find((item) => item.id === "operation")!.value);
      }
      return transport.fetch(request);
    });
    const session = new FileTaskSession(client);
    await session.start(new File(["synthetic"], "synthetic.wav"), "asr-quality");
    expect(session.getSnapshot().unknown).toBe(true);
    await session.refresh();
    expect(operationReads).toBe(1);
    expect(session.getSnapshot().job?.id).toBe("job-demo");
    await session.replay();
    expect(creates).toBe(1);
    session.dispose();
  });
  it("replays the original create intent after an unknown outcome without a second execution", async () => {
    const { session, transport, file } = fixture("create-unknown");
    await session.start(file, "asr-quality");
    expect(session.getSnapshot().unknown).toBe(true);
    expect(transport.stats.executions).toBe(1);
    await session.replay();
    expect(session.getSnapshot().job?.id).toBe("job-demo");
    expect(session.getSnapshot().unknown).toBe(false);
    expect(transport.stats.executions).toBe(1);
    expect(transport.stats.createKeys[0]).toBe(transport.stats.createKeys[1]);
    session.dispose();
  });

  it("keeps cancellation and resource release separate, including a lost cancellation response", async () => {
    const transport = createDemoTransport("cancel-unknown");
    const events = { blocked: true };
    const session = new FileTaskSession(
      new SpeechFileClient("http://127.0.0.1", eventsSwitchable(transport.fetch, events)),
    );
    const file = new File(["synthetic"], "synthetic.wav");
    await session.start(file, "asr-quality");
    // The page now follows the accepted Job on its own (#1367). This case is about the manual
    // cancel path, so the follow is stopped here; its first poll is still 2 s away, and the
    // stream is blocked above, so nothing can advance the Job behind the test's back.
    session.stopEvents();
    await session.cancel();
    expect(session.getSnapshot().unknown).toBe(true);
    expect(session.getSnapshot().job?.cleanup_state).toBe("pending");
    await session.refresh();
    expect(session.getSnapshot().job?.status).toBe("cancelling");
    await session.replay();
    expect(session.getSnapshot().cancellation?.accepted).toBe(true);
    expect(session.getSnapshot().job?.cleanup_state).toBe("pending");
    session.dispose();
  });

  it("resumes SSE with exact decimal cursors and re-reads state after expired history", async () => {
    const transport = createDemoTransport("history-expired");
    const events = { blocked: true };
    const session = new FileTaskSession(
      new SpeechFileClient("http://127.0.0.1", eventsSwitchable(transport.fetch, events)),
    );
    const file = new File(["synthetic"], "synthetic.wav");
    await session.start(file, "asr-quality");
    // Same reason: the automatic follow would consume the Job; this test drives `reconnect`.
    session.stopEvents();
    events.blocked = false;
    await session.reconnect();
    expect(session.getSnapshot().stream).toBe("history-expired");
    expect(session.getSnapshot().notice).toContain("重新读取");
    await session.reconnect();
    expect(session.getSnapshot().cursor).toBe("9007199254740993");
    expect(session.getSnapshot().job?.status).toBe("succeeded");
    await session.reconnect();
    expect(transport.stats.lastEventIds.at(-1)).toBe("9007199254740993");
    session.dispose();
  });

  it("shows conflict and failed jobs without automatic resubmission", async () => {
    const conflict = fixture("conflict");
    await conflict.session.start(conflict.file, "asr-quality");
    expect(conflict.session.getSnapshot().notice).toContain("idempotency_conflict");
    expect(conflict.session.getSnapshot().unknown).toBe(false);
    expect(conflict.transport.stats.createKeys).toHaveLength(1);
    conflict.session.dispose();
    const failed = fixture("failed");
    await failed.session.start(failed.file, "asr-quality");
    await failed.session.reconnect();
    expect(failed.session.getSnapshot().job?.status).toBe("failed");
    expect(failed.transport.stats.executions).toBe(1);
    failed.session.dispose();
  });

  it("follows the accepted job to its terminal state without asking the user to read it", async () => {
    // #1367: a submitted task that waits for a manual "读取原状态" press reads as stuck. The
    // page follows the Job itself and states the phase; no manual read happens in this test.
    const { session, file } = fixture("success");
    await session.start(file, "asr-quality");
    await waitFor(() => session.getSnapshot().job?.status === "succeeded");
    expect(session.getSnapshot().notice).toBe("转写已完成，制品已可下载。");
    expect(session.getSnapshot().stream).toBe("ended");
    session.dispose();
  });

  it("falls back to bounded polling when the event stream is not available", async () => {
    // The stream is the primary path; a receiver that cannot serve it must still take the
    // page to a terminal state, on the bounded cadence rather than a hot loop.
    const transport = createDemoTransport("success");
    const queued = fixtures.examples.find((item) => item.id === "queued-job")!.value;
    const succeeded = fixtures.examples.find((item) => item.id === "succeeded-job")!.value;
    let jobReads = 0;
    const client = new SpeechFileClient("http://127.0.0.1", async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      const path = new URL(request.url).pathname;
      if (path.endsWith("/events")) return new Response("unsupported", { status: 501 });
      if (path === "/v1/nexus/jobs/job-demo" && request.method === "GET") {
        jobReads += 1;
        return Response.json(jobReads > 1 ? succeeded : queued);
      }
      return transport.fetch(request);
    });
    const session = new FileTaskSession(client);
    await session.start(new File(["synthetic"], "synthetic.wav"), "asr-quality");
    await waitFor(() => session.getSnapshot().job?.status === "succeeded", 20_000);
    expect(session.getSnapshot().notice).toBe("转写已完成，制品已可下载。");
    expect(jobReads).toBeGreaterThan(1);
    session.dispose();
  }, 25_000);

  it("keeps following the original Job when the event stream and state reads lose connectivity", async () => {
    const transport = createDemoTransport("success");
    const succeeded = fixtures.examples.find((item) => item.id === "succeeded-job")!.value;
    let online = false;
    let jobReads = 0;
    const client = new SpeechFileClient("http://127.0.0.1", async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      const path = new URL(request.url).pathname;
      if (path === "/v1/nexus/jobs/job-demo/events") throw new TypeError("Failed to fetch");
      if (path === "/v1/nexus/jobs/job-demo" && request.method === "GET") {
        jobReads += 1;
        if (!online) throw new TypeError("Failed to fetch");
        return Response.json(succeeded);
      }
      return transport.fetch(request);
    });
    vi.useFakeTimers();
    const session = new FileTaskSession(client);
    try {
      await session.start(new File(["synthetic"], "synthetic.wav"), "asr-quality");
      await vi.advanceTimersByTimeAsync(0);
      expect(jobReads).toBe(1);
      await vi.advanceTimersByTimeAsync(1_999);
      expect(jobReads).toBe(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(jobReads).toBe(2);

      online = true;
      await vi.advanceTimersByTimeAsync(4_999);
      expect(jobReads).toBe(2);
      await vi.advanceTimersByTimeAsync(1);
      expect(session.getSnapshot().job?.status).toBe("succeeded");
      expect(session.getSnapshot().job?.artifacts).toHaveLength(1);
      expect(session.getSnapshot().stream).toBe("ended");
      expect(transport.stats.createKeys).toHaveLength(1);
      await vi.advanceTimersByTimeAsync(10_000);
      expect(jobReads).toBe(3);
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("leaves a silent event stream and retries a stalled read of the original Job", async () => {
    const transport = createDemoTransport("success");
    const succeeded = fixtures.examples.find((item) => item.id === "succeeded-job")!.value;
    let eventStreamCancelled = false;
    let firstReadAborted = false;
    let jobReads = 0;
    const client = new SpeechFileClient("http://127.0.0.1", async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      const path = new URL(request.url).pathname;
      if (path === "/v1/nexus/jobs/job-demo/events")
        return new Response(
          new ReadableStream({
            cancel: () => {
              eventStreamCancelled = true;
            },
          }),
          { headers: { "Content-Type": "text/event-stream" } },
        );
      if (path === "/v1/nexus/jobs/job-demo" && request.method === "GET") {
        jobReads += 1;
        if (jobReads === 1)
          return new Promise<Response>((_, reject) => {
            request.signal.addEventListener(
              "abort",
              () => {
                firstReadAborted = true;
                reject(new DOMException("Read was aborted", "AbortError"));
              },
              { once: true },
            );
          });
        return Response.json(succeeded);
      }
      return transport.fetch(request);
    });
    vi.useFakeTimers();
    const session = new FileTaskSession(client);
    try {
      await session.start(new File(["synthetic"], "synthetic.wav"), "asr-quality");
      await vi.advanceTimersByTimeAsync(74_999);
      expect(jobReads).toBe(0);
      await vi.advanceTimersByTimeAsync(1);
      expect(eventStreamCancelled).toBe(true);
      expect(jobReads).toBe(1);
      await vi.advanceTimersByTimeAsync(9_999);
      expect(firstReadAborted).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(firstReadAborted).toBe(true);
      await vi.advanceTimersByTimeAsync(2_000);
      expect(jobReads).toBe(2);
      expect(session.getSnapshot().job).toMatchObject({
        id: "job-demo",
        status: "succeeded",
      });
      expect(transport.stats.createKeys).toHaveLength(1);
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("keeps a quiet stream with heartbeats until the overall observation deadline", async () => {
    const transport = createDemoTransport("success");
    const beat = new TextEncoder().encode(": keepalive\n\n");
    let output: ReadableStreamDefaultController<Uint8Array> | undefined;
    let cancelled = false;
    let jobReads = 0;
    const client = new SpeechFileClient("http://127.0.0.1", async (input, init) => {
      const request = input instanceof Request ? input : new Request(input, init);
      const path = new URL(request.url).pathname;
      if (path === "/v1/nexus/jobs/job-demo/events")
        return new Response(
          new ReadableStream({
            start: (controller) => {
              output = controller;
            },
            cancel: () => {
              cancelled = true;
            },
          }),
          { headers: { "Content-Type": "text/event-stream" } },
        );
      if (path === "/v1/nexus/jobs/job-demo" && request.method === "GET") jobReads += 1;
      return transport.fetch(request);
    });
    vi.useFakeTimers();
    const session = new FileTaskSession(client);
    try {
      await session.start(new File(["synthetic"], "synthetic.wav"), "asr-quality");
      let elapsed = 0;
      while (elapsed + 60_000 < FOLLOW_DEADLINE_MS) {
        await vi.advanceTimersByTimeAsync(60_000);
        elapsed += 60_000;
        expect(jobReads).toBe(0);
        expect(cancelled).toBe(false);
        output?.enqueue(beat);
      }
      await vi.advanceTimersByTimeAsync(FOLLOW_DEADLINE_MS - elapsed);
      expect(cancelled).toBe(true);
      expect(jobReads).toBe(0);
      expect(session.getSnapshot().stream).toBe("ended");
      expect(session.getSnapshot().notice).toContain("任务状态未确认");
    } finally {
      session.dispose();
      vi.useRealTimers();
    }
  });

  it("surfaces artifact expiry and never returns stale cached content", async () => {
    const { session, file } = fixture("artifact-expired");
    await session.start(file, "asr-quality");
    await session.reconnect();
    expect(await session.download("artifact-demo")).toBeUndefined();
    expect(session.getSnapshot().notice).toContain("artifact_expired");
    session.dispose();
  });
});
