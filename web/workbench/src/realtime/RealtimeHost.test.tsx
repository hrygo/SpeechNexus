import { parse as parseEvent } from "@speechnexus/contracts/realtime-events";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import RealtimeHost from "./RealtimeHost";
import { RealtimeController, type RealtimeSocket } from "./realtime-session";
import { RealtimeJournal, realtimeJournalKey } from "./realtime-journal";
import { created, event, ready, request, session, storage } from "./realtime-fixtures";
import { duplexConnection, ttsPcm, ttsRequest } from "./tts-fixtures";
import type { RealtimeClient } from "./realtime-client";
import type { MicrophoneCapture, MicrophoneCaptureOptions } from "../media/microphone-capture";
import type { TtsPlayback } from "./tts-playback";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}
function expectUsableFocus(stage: string) {
  const focused = document.activeElement;
  expect
    .soft(
      {
        element: focused?.tagName,
        inWorkbench: screen.getByRole("region", { name: "实时字幕工作台" }).contains(focused),
        enabled: !focused?.matches(":disabled, [aria-disabled='true']"),
        focusable: focused?.matches("button, input, textarea, select, a[href], [tabindex]"),
      },
      stage,
    )
    .toMatchObject({ inWorkbench: true, enabled: true, focusable: true });
  if (focused instanceof HTMLElement && focused !== document.body)
    expect.soft(focused, stage).toBeVisible();
}
function fillReferences() {
  for (const [label, value] of [
    ["会话预设编号", "profile-demo"],
    ["预设版本", "1"],
    ["实时转写模型编号", "asr-quality"],
    ["模型版本", "1"],
  ])
    fireEvent.change(screen.getByLabelText(label!), { target: { value } });
}

class Socket extends EventTarget implements RealtimeSocket {
  readyState = 1;
  bufferedAmount = 0;
  send = vi.fn<(wire: string) => void>();
  close = vi.fn();
  message(value: unknown) {
    this.dispatchEvent(new MessageEvent("message", { data: JSON.stringify(value) }));
  }
}
function fixture(playback?: () => Promise<TtsPlayback>) {
  const s = storage(),
    socket = new Socket(),
    openSocket = vi.fn(() => socket),
    capture = vi.fn();
  const client = {
    create: vi.fn<RealtimeClient["create"]>().mockResolvedValue(session()),
    current: vi.fn<RealtimeClient["current"]>().mockResolvedValue(session()),
    cancel: vi
      .fn<RealtimeClient["cancel"]>()
      .mockResolvedValue({ ...session(), status: "draining", cleanup_state: "pending" }),
  };
  const controller = new RealtimeController(client, new RealtimeJournal(s), {
    socket: openSocket,
    capture,
    ...(playback ? { playback } : {}),
  });
  return { s, socket, openSocket, capture, client, controller };
}
async function create() {
  for (const [label, value] of [
    ["会话预设编号", "profile-demo"],
    ["预设版本", "1"],
    ["实时转写模型编号", "asr-quality"],
    ["模型版本", "1"],
  ])
    fireEvent.change(screen.getByLabelText(label!), { target: { value } });
  fireEvent.click(screen.getByRole("button", { name: "创建实时会话" }));
  await screen.findByText("session-demo");
}
describe("formal realtime ASR host", () => {
  it.each(["complete", "cancel", "cancel-before-start"] as const)(
    "runs live captions and voice playback on one duplex socket through %s",
    async (mode) => {
      let playbackState: ReturnType<TtsPlayback["snapshot"]>["state"] = "running";
      const push = vi.fn(),
        stop = vi.fn(() => {
          playbackState = "stopped";
          return Promise.resolve();
        });
      const playback = vi.fn<() => Promise<TtsPlayback>>().mockResolvedValue({
        push,
        stop,
        snapshot: () => ({ state: playbackState, received: 3, rendered: 0 }),
      });
      const f = fixture(playback);
      const { input, rest, handshake } = duplexConnection();
      f.client.create.mockResolvedValue(rest);
      f.client.current.mockResolvedValue(rest);
      const ending = deferred<void>(),
        ended = deferred<void>();
      let microphone: MicrophoneCaptureOptions | undefined;
      f.capture.mockImplementation((options: MicrophoneCaptureOptions) => {
        microphone = options;
        return Promise.resolve({
          token: "capture-duplex",
          sampleRate: 24000,
          stopping: ending.promise,
          closed: ended.promise,
          stop: () => {
            ending.resolve();
            ended.resolve();
            return ended.promise;
          },
          snapshot: { state: "running", reason: undefined },
        } satisfies MicrophoneCapture);
      });
      render(<RealtimeHost controller={f.controller} />);
      const click = (name: string) => fireEvent.click(screen.getByRole("button", { name }));
      expect(f.client.create).not.toHaveBeenCalled();
      fillReferences();
      fireEvent.click(screen.getByRole("checkbox", { name: "同时实时配音" }));
      for (const [label, value] of [
        ["实时配音模型编号", "tts-demo"],
        ["配音模型版本", "1"],
        ["发布声音编号", "voice-demo"],
        ["声音版本", "1"],
      ])
        fireEvent.change(screen.getByLabelText(label!), { target: { value } });
      click("创建实时会话");
      await screen.findByText("session-demo");
      expect(f.client.create).toHaveBeenCalledExactlyOnceWith(input, expect.any(String));
      expect(new RealtimeJournal(f.s).load().request).toEqual(input);
      click("连接此会话");
      await waitFor(() => expect(f.openSocket).toHaveBeenCalledTimes(1));
      act(() => {
        f.socket.message(created());
        f.socket.message(handshake);
      });
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "开启实时配音" })).toBeEnabled(),
      );
      expect(f.capture).not.toHaveBeenCalled();
      expect(playback).not.toHaveBeenCalled();
      click("开始麦克风采集");
      if (mode === "cancel-before-start") {
        act(() =>
          f.socket.message(
            event(
              "nexus.operation.done",
              {
                operation_id: "root-tts",
                kind: "tts",
                status: "cancelled",
                cleanup_state: "complete",
              },
              1,
            ),
          ),
        );
        expect(await screen.findByText(/root-tts · cancelled/)).toBeVisible();
        expect(screen.getByRole("button", { name: "开启实时配音" })).toBeDisabled();
        expect(playback).not.toHaveBeenCalled();
        expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("采集中");
        expect(f.socket.send).not.toHaveBeenCalled();
        expect(f.client.cancel).not.toHaveBeenCalled();
        f.controller.dispose();
        return;
      }
      click("开启实时配音");
      await waitFor(() => expect(f.socket.send).toHaveBeenCalledTimes(1));
      const start = parseEvent("RealtimeEvent", JSON.parse(f.socket.send.mock.calls[0]![0]));
      if (start.type !== "nexus.tts.start") throw Error("Missing duplex TTS start");
      const utteranceId = start.utterance_id;
      const emitTts = (type: string, fields: Record<string, unknown>, seq: number) =>
        f.socket.message(
          event(
            `nexus.tts.${type}`,
            { operation_id: "root-tts", utterance_id: utteranceId, ...fields },
            seq,
          ),
        );
      act(() => emitTts("started", { audio: ttsRequest().audio!.output, text_credit: 100 }, 1));
      fireEvent.change(screen.getByLabelText("配音文本"), { target: { value: "合成文本" } });
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "发送配音文本" })).toBeEnabled(),
      );
      click("发送配音文本");
      await waitFor(() => expect(f.socket.send).toHaveBeenCalledTimes(2));
      expect(screen.getByRole("button", { name: "结束配音输入" })).toBeDisabled();
      expect(screen.getByLabelText("配音文本")).toHaveValue("合成文本");
      await act(() =>
        microphone!.onFrame(
          {
            token: "capture-duplex",
            startSample: 0,
            sampleRate: 24000,
            samples: new Float32Array(2400),
          },
          new AbortController().signal,
        ),
      );
      expect(JSON.parse(f.socket.send.mock.calls[2]![0])).toMatchObject({
        type: "input_audio_buffer.append",
      });
      act(() => {
        f.socket.message(
          event("nexus.input.ack", { accepted_through_sample: 2400, credit_samples: 21600 }, 2),
        );
        emitTts("text_ack", { accepted_through_text_seq: 1, text_credit: 96 }, 3);
      });
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "结束配音输入" })).toBeEnabled(),
      );
      expect(screen.getByLabelText("配音文本")).toHaveValue("");
      click("结束配音输入");
      await waitFor(() => expect(f.socket.send).toHaveBeenCalledTimes(4));
      expect(JSON.parse(f.socket.send.mock.calls[3]![0])).toMatchObject({
        type: "nexus.tts.finish_text",
        utterance_id: utteranceId,
      });
      click("提交当前语音段");
      await waitFor(() => expect(f.socket.send).toHaveBeenCalledTimes(5));
      act(() => {
        emitTts(
          "audio.delta",
          { audio: ttsPcm(), start_sample: 0, sample_count: 3, chunk_seq: 1 },
          4,
        );
        f.socket.message(
          event(
            "nexus.transcription.segment_closed",
            {
              operation_id: "root-asr",
              segment_id: "segment-1",
              item_id: "item-1",
              content_index: 0,
              reason: "client_commit",
              sample_span: { start: 0, end: 2400 },
            },
            5,
          ),
        );
        f.socket.message({
          type: "conversation.item.input_audio_transcription.completed",
          event_id: "final-caption",
          item_id: "item-1",
          content_index: 0,
          transcript: "双工字幕",
          usage: { type: "duration", seconds: 0.1 },
        });
      });
      const captions = screen.getByRole("region", { name: "当前会话字幕" });
      expect(await within(captions).findByText("双工字幕")).toBeVisible();
      expect(push).toHaveBeenCalledExactlyOnceWith(0, new Float32Array([0, 0.5, -1]));
      expect(f.openSocket).toHaveBeenCalledTimes(1);
      expect(JSON.stringify([...f.s.values])).not.toContain("合成文本");
      click("停止本地播放");
      await waitFor(() => expect(stop).toHaveBeenCalledTimes(1));
      expect(f.socket.send).toHaveBeenCalledTimes(5);
      expect(f.client.cancel).not.toHaveBeenCalled();
      expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("采集中");
      if (mode === "cancel") {
        click("取消本次配音");
        await waitFor(() => expect(f.socket.send).toHaveBeenCalledTimes(6));
        expect(JSON.parse(f.socket.send.mock.calls[5]![0])).toMatchObject({
          type: "nexus.tts.cancel",
          utterance_id: utteranceId,
        });
        expect(await screen.findByText("配音取消待确认，字幕可继续。")).toBeVisible();
        act(() =>
          f.socket.message({
            type: "error",
            event_id: "cancel-unknown-response",
            error: {
              code: "tts_cancellation_outcome_unknown",
              message: "The original cancellation outcome is unknown.",
              type: "invalid_request_error",
              param: null,
              request_id: "request-demo",
              retryable: false,
            },
          }),
        );
        await act(() =>
          microphone!.onFrame(
            {
              token: "capture-duplex",
              startSample: 2400,
              sampleRate: 24000,
              samples: new Float32Array(2400),
            },
            new AbortController().signal,
          ),
        );
        expect(JSON.parse(f.socket.send.mock.calls[6]![0])).toMatchObject({
          type: "input_audio_buffer.append",
        });
      }
      const operations = (["asr", "tts"] as const).map((kind) => {
        const cancelled = mode === "cancel" && kind === "tts";
        return {
          kind,
          operation_id: `root-${kind}`,
          status: cancelled ? ("cancelled" as const) : ("succeeded" as const),
          cleanup_state: "complete" as const,
          receipt_id: cancelled ? null : `${kind}-final`,
        };
      });
      f.client.current.mockResolvedValue({
        ...rest,
        status: "closed",
        cleanup_state: "complete",
        connection_url: null,
        closed_at: new Date().toISOString(),
        terminal_operations: operations,
      });
      act(() => {
        operations.forEach(({ receipt_id, ...operation }, i) => {
          f.socket.message(
            event(
              "nexus.operation.done",
              {
                ...operation,
                ...(receipt_id
                  ? {
                      receipt: {
                        receipt_id,
                        requested: {},
                        effective: {},
                        observed: {},
                        missing: [],
                        unknown: [],
                      },
                    }
                  : {}),
              },
              6 + i,
            ),
          );
        });
        f.socket.message(
          event(
            "nexus.session.closed",
            {
              status: "closed",
              cleanup_state: "complete",
              operations: operations.map(({ kind, operation_id, status, receipt_id }) => ({
                kind,
                operation_id,
                status,
                receipt_id,
              })),
            },
            8,
          ),
        );
        f.socket.dispatchEvent(new Event("close"));
      });
      await waitFor(() =>
        expect(f.controller.getSnapshot().tts?.utterance?.done?.operation_id).toBe("root-tts"),
      );
      expect(await screen.findByText("连接已结束")).toBeVisible();
      expect(f.controller.getSnapshot().stream?.operations).toMatchObject([
        { id: "root-asr", receiptId: "asr-final" },
      ]);
      expect(f.controller.getSnapshot().tts?.utterance?.done?.status).toBe(
        mode === "cancel" ? "cancelled" : "succeeded",
      );
      expect(f.client.cancel).not.toHaveBeenCalled();
      f.controller.dispose();
    },
  );
  it("shows the previous input gap after a microphone interruption before any final", async () => {
    const f = fixture();
    const interrupted = deferred<void>();
    const closed = deferred<void>();
    f.capture.mockResolvedValue({
      token: "capture",
      sampleRate: 24000,
      stopping: interrupted.promise,
      closed: closed.promise,
      stop: () => {
        closed.resolve();
        return closed.promise;
      },
      snapshot: { state: "failed", reason: "capture_device_ended" },
    } satisfies MicrophoneCapture);
    render(<RealtimeHost controller={f.controller} />);
    await create();
    fireEvent.click(screen.getByRole("button", { name: "连接此会话" }));
    await waitFor(() => expect(f.openSocket).toHaveBeenCalledTimes(1));
    act(() => {
      f.socket.message(created());
      f.socket.message(ready());
    });
    fireEvent.click(screen.getByRole("button", { name: "开始麦克风采集" }));
    await waitFor(() =>
      expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("采集中"),
    );
    await act(async () => {
      interrupted.resolve();
      await closed.promise;
    });
    expect(screen.getByText("存在输入或连接缺口")).toBeVisible();
    expect(screen.queryByText(/已开始新的会话边界/)).not.toBeInTheDocument();
    expect(screen.getByLabelText("本标签页最终正文草稿")).toHaveValue("");
    expect(f.client.cancel).toHaveBeenCalledExactlyOnceWith(
      "session-demo",
      "abort",
      expect.any(String),
    );

    f.client.current.mockResolvedValue({
      ...session(),
      status: "closed",
      cleanup_state: "complete",
      connection_url: null,
      closed_at: "2026-10-24T00:00:00Z",
    });
    await act(() => f.controller.refresh());
    f.client.create.mockResolvedValue({
      ...session(),
      id: "session-fresh",
      connection_url: "/v1/realtime?session_id=session-fresh",
    });
    fireEvent.click(screen.getByRole("button", { name: "创建实时会话" }));
    expect(await screen.findByText("session-fresh")).toBeVisible();
    expect(f.client.create).toHaveBeenCalledTimes(2);
    expect(f.client.create.mock.calls[1]?.[1]).not.toBe(f.client.create.mock.calls[0]?.[1]);
    expect(f.client.cancel).toHaveBeenCalledTimes(1);
    expect(f.openSocket).toHaveBeenCalledTimes(1);
    expect(f.capture).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/已开始新的会话边界/)).toBeVisible();
    f.controller.dispose();
  });
  it("shows the original operation and receipt IDs from recovered REST state", async () => {
    const f = fixture();
    await f.controller.create(request());
    f.client.current.mockResolvedValue({
      ...session(),
      status: "closed",
      cleanup_state: "complete",
      connection_url: null,
      closed_at: "2026-10-24T00:00:00Z",
      terminal_operations: [
        {
          operation_id: "operation-original",
          kind: "asr",
          status: "succeeded",
          cleanup_state: "complete",
          receipt_id: "receipt-original",
        },
        {
          operation_id: "operation-no-receipt",
          kind: "asr",
          status: "cancelled",
          cleanup_state: "complete",
        },
      ],
    });
    await f.controller.refresh();
    render(<RealtimeHost controller={f.controller} />);
    expect(screen.getByText(/operation-original/)).toHaveTextContent(
      "执行回执编号：receipt-original",
    );
    expect(screen.getByText(/operation-no-receipt/)).not.toHaveTextContent("执行回执编号");
    f.controller.dispose();
  });
  it("keeps usable keyboard focus through pending creation, unknown result and original-key replay", async () => {
    const f = fixture(),
      first = deferred<ReturnType<typeof session>>(),
      replay = deferred<ReturnType<typeof session>>();
    f.client.create
      .mockReset()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(replay.promise);
    render(<RealtimeHost controller={f.controller} />);
    fillReferences();
    const submit = screen.getByRole("button", { name: "创建实时会话" });
    submit.focus();
    expect(submit).toHaveFocus();
    fireEvent.click(submit);
    expect(f.client.create).toHaveBeenCalledTimes(1);
    expect(submit).toBeDisabled();
    expectUsableFocus("creation pending must not strand focus on the disabled submit button");
    await act(async () => {
      first.reject(Error("synthetic lost response"));
      await first.promise.catch(() => {});
    });
    expect(screen.getByRole("alert")).toHaveTextContent("提交结果尚未确认");
    const retry = screen.getByRole("button", { name: "按原键重放" });
    expect(retry).toBeEnabled();
    expectUsableFocus("unknown result must leave a keyboard recovery destination");
    retry.focus();
    fireEvent.click(retry);
    expect(retry).toBeDisabled();
    expectUsableFocus("replay pending must leave the now-disabled retry button");
    await act(async () => {
      replay.resolve(session());
      await replay.promise;
    });
    expect(screen.getByText("session-demo")).toBeInTheDocument();
    expect(f.client.create.mock.calls[1]).toEqual(f.client.create.mock.calls[0]);
    expect(screen.queryByRole("button", { name: "按原键重放" })).not.toBeInTheDocument();
    expectUsableFocus("successful replay must not leave focus on BODY after removing retry");
    f.controller.dispose();
  });
  it("keeps usable focus when connecting and starting microphone capture disable their triggers", async () => {
    const f = fixture(),
      reading = deferred<ReturnType<typeof session>>(),
      opening = deferred<MicrophoneCapture>(),
      closed = deferred<void>();
    await f.controller.create(request());
    f.client.current.mockReturnValue(reading.promise);
    f.capture.mockReturnValue(opening.promise);
    render(<RealtimeHost controller={f.controller} />);
    const connect = screen.getByRole("button", { name: "连接此会话" });
    connect.focus();
    expect(connect).toHaveFocus();
    fireEvent.click(connect);
    expect(connect).toBeDisabled();
    expectUsableFocus("connection pending must leave the disabled connect button");
    await act(async () => {
      reading.resolve(session());
      await reading.promise;
    });
    act(() => {
      f.socket.message(created());
      f.socket.message(ready());
    });
    const start = screen.getByRole("button", { name: "开始麦克风采集" });
    expect(start).toBeEnabled();
    start.focus();
    expect(start).toHaveFocus();
    fireEvent.click(start);
    expect(f.capture).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("正在请求设备");
    expectUsableFocus("microphone permission pending must leave the disabled start button");
    await act(async () => {
      opening.resolve({
        token: "synthetic-capture",
        sampleRate: 24000,
        snapshot: { state: "running", reason: undefined },
        stopping: new Promise<void>(() => {}),
        closed: closed.promise,
        stop: () => {
          closed.resolve();
          return closed.promise;
        },
      });
      await opening.promise;
    });
    expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("采集中");
    expectUsableFocus("running capture must leave an enabled keyboard destination");
    f.controller.dispose();
  });
  it.each(["host", "outside", "body", "hidden"] as const)(
    "repairs a disconnected control only while focus belongs to this visible host: %s",
    async (destination) => {
      const f = fixture();
      await f.controller.create(request());
      render(
        <>
          <button>其他工作区入口</button>
          <RealtimeHost controller={f.controller} />
        </>,
      );
      await act(() => f.controller.connect());
      act(() => {
        f.socket.message(created());
        f.socket.message(ready());
      });
      const drain = screen.getByRole("button", { name: "停止采集并排空" });
      expect(drain).toBeEnabled();
      drain.focus();
      if (destination === "outside") screen.getByRole("button", { name: "其他工作区入口" }).focus();
      if (destination === "body") {
        fireEvent.pointerDown(document.body);
        drain.blur();
      }
      const hidden =
        destination === "hidden"
          ? vi.spyOn(document, "hidden", "get").mockReturnValue(true)
          : undefined;
      try {
        act(() => {
          f.socket.dispatchEvent(new CloseEvent("close"));
        });
        expect(drain).toBeDisabled();
        if (destination === "host")
          expectUsableFocus("disconnect must repair a disabled focused control");
        else if (destination === "outside")
          expect(screen.getByRole("button", { name: "其他工作区入口" })).toHaveFocus();
        else if (destination === "body") expect(document.body).toHaveFocus();
        else expect(screen.getByRole("heading", { name: "实时字幕" })).not.toHaveFocus();
      } finally {
        hidden?.mockRestore();
        f.controller.dispose();
      }
    },
  );
  it.each([true, false])(
    "does not steal user-moved focus when creation settles with active=%s",
    async (active) => {
      const f = fixture(),
        creating = deferred<ReturnType<typeof session>>();
      f.client.create.mockReturnValue(creating.promise);
      const view = render(
        <>
          <button>其他工作区入口</button>
          <RealtimeHost controller={f.controller} />
        </>,
      );
      fillReferences();
      const submit = screen.getByRole("button", { name: "创建实时会话" });
      submit.focus();
      fireEvent.click(submit);
      const destination = active
        ? screen.getByLabelText("本标签页最终正文草稿")
        : screen.getByRole("button", { name: "其他工作区入口" });
      destination.focus();
      if (!active)
        view.rerender(
          <>
            <button>其他工作区入口</button>
            <RealtimeHost controller={f.controller} active={false} />
          </>,
        );
      expect(destination).toHaveFocus();
      await act(async () => {
        creating.resolve(session());
        await creating.promise;
      });
      expect(screen.getByText("session-demo")).toBeInTheDocument();
      expect(destination).toHaveFocus();
      f.controller.dispose();
    },
  );
  it.each(["resolve", "reject"] as const)(
    "shows local cleanup %s independently of released remote session",
    async (outcome) => {
      const f = fixture();
      let resolve!: () => void;
      let reject!: (error: Error) => void;
      const closing = new Promise<void>((yes, no) => {
        resolve = yes;
        reject = no;
      });
      f.capture.mockResolvedValue({
        token: "capture",
        sampleRate: 24000,
        stopping: new Promise<void>(() => {}),
        snapshot: { state: "running", reason: undefined },
        closed: closing,
        stop: () => closing,
      });
      await f.controller.create(request());
      await f.controller.connect();
      f.socket.message(created());
      f.socket.message(ready());
      await f.controller.startCapture();
      const complete = {
        ...session(),
        status: "closed" as const,
        cleanup_state: "complete" as const,
        connection_url: null,
        closed_at: new Date().toISOString(),
      };
      f.client.cancel.mockResolvedValue(complete);
      f.client.current.mockResolvedValue(complete);
      render(<RealtimeHost controller={f.controller} />);
      await act(async () => {
        await f.controller.close("abort");
        await f.controller.refresh();
      });
      expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("正在停止");
      const create = screen.getByRole("button", { name: "创建实时会话" });
      expect(create).toBeDisabled();
      if (outcome === "resolve") {
        await act(async () => {
          resolve();
          await closing;
        });
        await waitFor(() => expect(create).toBeEnabled());
        expect(screen.getByTestId("asr-microphone-state")).toHaveTextContent("已停止");
      } else {
        await act(async () => {
          reject(Error("synthetic close failure"));
          await closing.catch(() => {});
        });
        await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent("释放未确认"));
        await act(async () => {
          await f.controller.refresh();
        });
        expect(screen.getByTestId("asr-microphone-state")).not.toHaveTextContent("已停止");
        expect(create).toBeDisabled();
      }
      f.controller.dispose();
    },
  );
  it("has empty deployment references, no automatic media/connection, and admits capture only after ready", async () => {
    const f = fixture();
    render(<RealtimeHost controller={f.controller} />);
    expect(screen.getByLabelText("会话预设编号")).toHaveValue("");
    expect(f.client.create).not.toHaveBeenCalled();
    expect(f.capture).not.toHaveBeenCalled();
    await create();
    expect(screen.getByRole("button", { name: "开始麦克风采集" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "连接此会话" }));
    await act(async () => {
      await Promise.resolve();
    });
    act(() => {
      f.socket.message(created());
    });
    expect(screen.getByRole("button", { name: "开始麦克风采集" })).toBeDisabled();
    act(() => f.socket.message(ready()));
    expect(screen.getByRole("button", { name: "开始麦克风采集" })).toBeEnabled();
    expect(screen.getByText(/当前部署共享/)).toBeInTheDocument();
  });
  it.each(["asr", "duplex"] as const)(
    "shows an uncommitted %s hypothesis until the clear confirmation arrives",
    async (mode) => {
      const f = fixture();
      const connection =
        mode === "duplex"
          ? duplexConnection()
          : { input: request(), rest: session(), handshake: ready() };
      f.client.create.mockResolvedValue(connection.rest);
      f.client.current.mockResolvedValue(connection.rest);
      const stopped = deferred<void>();
      let microphone: MicrophoneCaptureOptions | undefined;
      f.capture.mockImplementation((options: MicrophoneCaptureOptions) => {
        microphone = options;
        return Promise.resolve({
          token: "capture-preview",
          sampleRate: 24000,
          stopping: stopped.promise,
          closed: stopped.promise,
          stop: () => {
            stopped.resolve();
            return stopped.promise;
          },
          snapshot: { state: "running", reason: undefined },
        } satisfies MicrophoneCapture);
      });
      render(<RealtimeHost controller={f.controller} />);
      await act(() => f.controller.create(connection.input));
      fireEvent.click(screen.getByRole("button", { name: "连接此会话" }));
      await waitFor(() => expect(f.openSocket).toHaveBeenCalledTimes(1));
      act(() => {
        f.socket.message(created());
        f.socket.message(connection.handshake);
      });
      const capture = screen.getByRole("button", { name: "开始麦克风采集" });
      await waitFor(() => expect(capture).toBeEnabled());
      const clear = screen.getByRole("button", { name: "清空当前音频缓冲" });
      expect(clear).toBeDisabled();
      fireEvent.click(capture);
      await waitFor(() => expect(f.capture).toHaveBeenCalledTimes(1));
      await act(() =>
        microphone!.onFrame(
          {
            token: "capture-preview",
            sampleRate: 24000,
            startSample: 0,
            samples: new Float32Array(2400),
          },
          new AbortController().signal,
        ),
      );
      const seq = mode === "duplex" ? 1 : 2;
      act(() =>
        f.socket.message(
          event(
            "nexus.transcription.hypothesis",
            {
              operation_id: "asr-operation",
              segment_id: "open-preview",
              item_id: "open-preview-item",
              sample_span: { start: 0, end: 2400 },
              revision: 1,
              text: "提交前的实时字幕",
            },
            seq,
          ),
        ),
      );
      expect(await screen.findByText("提交前的实时字幕")).toBeVisible();
      expect(clear).toBeEnabled();
      fireEvent.click(clear);
      await waitFor(() => expect(f.socket.send).toHaveBeenCalledTimes(2));
      const command = parseEvent("RealtimeEvent", JSON.parse(f.socket.send.mock.calls[1]![0]));
      expect(command.type).toBe("input_audio_buffer.clear");
      expect(command.event_id).toBeTypeOf("string");
      expect(screen.getByText("提交前的实时字幕")).toBeVisible();
      act(() =>
        f.socket.message({
          type: "input_audio_buffer.cleared",
          event_id: "clear-confirmation",
        }),
      );
      await waitFor(() => expect(screen.queryByText("提交前的实时字幕")).not.toBeInTheDocument());
      expect(screen.getByLabelText("本标签页最终正文草稿")).toHaveValue("");
    },
  );
  it("shows immutable empty final independently of required failure and unverified metadata", async () => {
    const f = fixture();
    render(<RealtimeHost controller={f.controller} />);
    await create();
    await act(async () => {
      await f.controller.connect();
    });
    act(() => {
      f.socket.message(created());
      f.socket.message(ready());
      f.socket.message(
        event(
          "nexus.transcription.hypothesis",
          {
            operation_id: "operation-demo",
            segment_id: "segment-demo",
            item_id: "item-demo",
            revision: 1,
            text: "<b>预览</b>",
            sample_span: { start: 0, end: 2400 },
          },
          2,
        ),
      );
    });
    expect(screen.getByText("<b>预览</b>")).toBeInTheDocument();
    act(() => {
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
    });
    expect(screen.getByText("正文已完成（空文本）")).toBeInTheDocument();
    expect(screen.getByText(/整体执行失败/)).toBeInTheDocument();
    expect(screen.getByLabelText("本标签页最终正文草稿")).toHaveValue("");
    expect(screen.queryByText("<b>预览</b>")).not.toBeInTheDocument();
  });
  it("does not overwrite corrupt storage or fabricate availability", () => {
    const s = storage();
    s.setItem(realtimeJournalKey, "broken");
    render(<RealtimeHost storage={s} />);
    expect(screen.getByRole("alert")).toHaveTextContent("恢复信息不可读取");
    expect(s.getItem(realtimeJournalKey)).toBe("broken");
    expect(screen.queryByRole("button", { name: "创建实时会话" })).not.toBeInTheDocument();
  });
});
