import { fireEvent, render, screen } from "@testing-library/react";
import { AppShell } from "@speechnexus/shared";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "./App";

afterEach(() => {
  window.history.replaceState(null, "", "/");
  vi.restoreAllMocks();
});

describe("workbench workstation shell", () => {
  it("renders the 9 enterprise workbench routes and keeps first paint to /v1/nexus/version only", () => {
    const requestedUrls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = input instanceof Request ? input.url : String(input);
      requestedUrls.push(new URL(url, window.location.origin).pathname);
      return Promise.resolve(new Response("{}", { status: 404 }));
    });

    render(<App />);

    expect(
      screen.getByRole("heading", { level: 1, name: "创作总览与项目作品库" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "创作总览" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(screen.getByRole("button", { name: "文件转写" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "配音台" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "音色设计" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "音色克隆" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "共享音色库" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "实时字幕" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "会议助手" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "语音助手" })).toBeInTheDocument();

    // Legacy non-enterprise primary navigation entries are retired.
    expect(screen.queryByRole("button", { name: "有声书导出" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "提词阅读" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "删除与恢复" })).not.toBeInTheDocument();

    // First-paint request budget: only GET /v1/nexus/version is permitted.
    expect(requestedUrls).toEqual(["/v1/nexus/version"]);
  });

  it("opens voice design studio and retains unsubmitted draft text across navigation", async () => {
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: "音色设计" }));
    const input = await screen.findByLabelText("声音描述");
    expect(screen.getByLabelText("创作模型编号")).toHaveValue("");
    fireEvent.change(input, { target: { value: "待确认设计😀" } });
    fireEvent.click(screen.getByRole("button", { name: "文件转写" }));
    fireEvent.click(screen.getByRole("button", { name: "音色设计" }));
    expect(screen.getByLabelText("声音描述")).toHaveValue("待确认设计😀");
  });

  it("switches between file ASR and dubbing single-TTS without submitting requests", () => {
    vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => undefined);
    vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => undefined);
    render(<App />);

    fireEvent.click(screen.getByRole("button", { name: "配音台" }));
    fireEvent.click(screen.getByRole("tab", { name: "文本配音" }));
    expect(screen.getByLabelText("配音模型")).toHaveValue("");
    expect(screen.queryByLabelText("音频文件")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "文件转写" }));
    expect(screen.getByLabelText("音频文件")).toBeInTheDocument();
    expect(screen.queryByLabelText("配音模型")).not.toBeInTheDocument();
  });

  it("opens the production manuscript consumer inside Overview and reports actual unavailable service", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValue(
      new Response(
        JSON.stringify({
          error: {
            code: "workbench_unavailable",
            type: "service_unavailable_error",
            message: "Synthetic failure",
            param: null,
            request_id: "request-demo",
            retryable: false,
          },
        }),
        { status: 503, headers: { "Content-Type": "application/json" } },
      ),
    );
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: "项目与稿件" }));
    await screen.findByRole("region", { name: "项目与稿件工作台" });
    await screen.findByText("读取未完成。已有草稿仍保留，请检查连接后重新读取。");
    expect(screen.getByRole("button", { name: "创建项目" })).toBeDisabled();
  });

  it("uses ?view=<route> query parameter so StaticFiles reloads stay on the same screen", () => {
    render(<App />);
    fireEvent.click(screen.getByRole("button", { name: "共享音色库" }));
    expect(window.location.search).toBe("?view=voices");
    expect(
      screen.getByRole("heading", { level: 1, name: "共享音色库与版本治理" }),
    ).toBeInTheDocument();
  });

  it("supports controlled AppShell status props and decorative header brand mark", () => {
    const { container } = render(
      <AppShell
        surface="智能语音工作台"
        tone="workbench"
        eyebrow="SpeechNexus / Workbench"
        title="受控状态验证"
        description="验证受控状态指示器"
        boundaryNote="当前部署共享"
        statusTitle="语音契约已冻结"
        statusDetail="等待联调"
        statusState="contract"
      >
        <div>内容区</div>
      </AppShell>,
    );

    expect(screen.getByText("语音契约已冻结")).toBeInTheDocument();
    expect(screen.getByText("等待联调")).toBeInTheDocument();
    expect(container.querySelector(".status-dot")).toHaveAttribute("data-state", "contract");
    expect(container.querySelector(".brand svg")).toHaveAttribute("aria-hidden", "true");
  });
});
