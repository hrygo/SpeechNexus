import { createRef } from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import {
  AvailabilityHeatStrip,
  CommandPalette,
  EnterpriseMetricCard,
  Kbd,
  LiveVUMeter14,
  PauseSplitVisualizer,
  SidebarStatusCard,
  VRAMBudgetGauge,
  VoicePersonaAvatar,
  WaveformScrubber,
  WorkstationShell,
  applyThemePreference,
  type CommandItem,
  type LiveVUMeterHandle,
} from "@speechnexus/shared";
import { afterEach, describe, expect, it, vi } from "vitest";

function invokeReactOnClick(button: HTMLButtonElement): "invoked" | "unreachable" {
  const key = Object.keys(button).find((name) => name.startsWith("__reactProps$"));
  if (!key) return "unreachable";
  const props = (button as unknown as Record<string, { onClick?: () => void }>)[key];
  if (!props || typeof props.onClick !== "function") return "unreachable";
  props.onClick();
  return "invoked";
}

afterEach(() => {
  delete document.documentElement.dataset.theme;
  vi.restoreAllMocks();
});

describe("WorkstationShell, CommandPalette, ThemeController & Kbd", () => {
  it("renders 3-column anatomy, toggles inspector with Alt+I, cycles theme, and makes zero fetch calls", () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const onSelectOverview = vi.fn();

    render(
      <WorkstationShell
        tone="admin"
        pageTitle="平台运行总览"
        pageSubtitle="同构集群只读拓扑"
        surfaces={[
          { tone: "workbench", label: "智能语音工作台", href: "/workbench", active: false },
          { tone: "admin", label: "平台管理中心", href: "/admin", active: true },
        ]}
        navItems={[
          {
            id: "overview",
            group: "观测",
            label: "运行总览",
            active: true,
            onSelect: onSelectOverview,
          },
          {
            id: "observability",
            group: "观测",
            label: "运行监控",
            state: "contract",
            onSelect: vi.fn(),
          },
        ]}
        sidebarStatus={
          <SidebarStatusCard
            health="unknown"
            primaryLabel="计算节点"
            secondaryDetail="等待只读状态同步"
          />
        }
        inspectorTitle="合规自检"
        inspector={<p>内网隔离配置快照</p>}
        commands={[
          {
            id: "cmd-obs",
            group: "导航",
            title: "前往运行监控",
            shortcut: ["G", "M"],
            onSelect: onSelectOverview,
          },
        ]}
      >
        <div>主工作区内容</div>
      </WorkstationShell>,
    );

    expect(fetchSpy).not.toHaveBeenCalled();
    expect(screen.getByRole("heading", { level: 1, name: "平台运行总览" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "平台管理中心" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(screen.getByRole("button", { name: "运行总览" })).toHaveAttribute(
      "aria-current",
      "page",
    );
    expect(screen.getByRole("search")).toBeInTheDocument();
    expect(screen.getByRole("complementary", { name: "合规自检" })).toBeInTheDocument();
    expect(screen.getByRole("status", { name: /计算节点：状态未知或未连接/ })).toBeInTheDocument();

    // Alt+I toggles inspector closed and open
    fireEvent.keyDown(window, { key: "i", altKey: true });
    expect(screen.queryByRole("complementary", { name: "合规自检" })).not.toBeInTheDocument();
    fireEvent.keyDown(window, { key: "i", altKey: true });
    expect(screen.getByRole("complementary", { name: "合规自检" })).toBeInTheDocument();

    // Theme cycling: light (default) -> dark -> system -> light
    const themeBtn = screen.getByRole("button", { name: /切换界面主题/ });
    fireEvent.click(themeBtn);
    expect(document.documentElement.dataset.theme).toBe("dark");
    fireEvent.click(themeBtn);
    expect(document.documentElement.dataset.theme).toBeUndefined();
    fireEvent.click(themeBtn);
    expect(document.documentElement.dataset.theme).toBe("light");

    // Ctrl+K opens CommandPalette
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(screen.getByRole("dialog", { name: "全局命令与导航面板" })).toBeInTheDocument();
  });

  it("enforces two-layer disabled guard on CommandPalette items and supports keyboard filtering", () => {
    const enabledSpy = vi.fn();
    const disabledSpy = vi.fn();
    const onClose = vi.fn();
    const items: CommandItem[] = [
      {
        id: "open-asr",
        group: "工作台",
        title: "录音转写校对",
        shortcut: ["Ctrl", "1"],
        onSelect: enabledSpy,
      },
      {
        id: "locked-drain",
        group: "运维",
        title: "强制停机",
        disabled: true,
        disabledReason: "在途租约尚未归零",
        onSelect: disabledSpy,
      },
    ];

    render(<CommandPalette open onClose={onClose} items={items} />);
    const dialog = screen.getByRole("dialog", { name: "全局命令与导航面板" });
    const lockedBtn = within(dialog).getByRole<HTMLButtonElement>("option", { name: /强制停机/ });

    // Layer 0 (presentation): disabled
    expect(lockedBtn).toBeDisabled();
    expect(disabledSpy).not.toHaveBeenCalled();

    // Layer 1 (DOM attribute stripped + click)
    lockedBtn.disabled = false;
    fireEvent.click(lockedBtn);
    expect(disabledSpy).not.toHaveBeenCalled();

    // Layer 2 (direct React onClick handler invocation)
    expect(invokeReactOnClick(lockedBtn)).toBe("invoked");
    expect(disabledSpy).not.toHaveBeenCalled();

    // Keyboard filter + Enter selects enabled item
    const search = screen.getByRole("searchbox", { name: "搜索命令与导航" });
    fireEvent.change(search, { target: { value: "转写" } });
    fireEvent.keyDown(dialog, { key: "Enter" });
    expect(enabledSpy).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("renders ASCII Kbd keycaps and applies theme preferences directly", () => {
    const { container } = render(<Kbd keys={["Ctrl", "Enter"]} />);
    const kbds = Array.from(container.querySelectorAll("kbd")).map((el) => el.textContent);
    expect(kbds).toEqual(["Ctrl", "Enter"]);

    applyThemePreference("dark");
    expect(document.documentElement.dataset.theme).toBe("dark");
    applyThemePreference("system");
    expect(document.documentElement.dataset.theme).toBeUndefined();
  });
});

describe("Shared Telemetry Primitives (01, 02, 11)", () => {
  it("renders EnterpriseMetricCard sparkline, SLO threshold, and honest empty contract state", () => {
    const { container, rerender } = render(
      <EnterpriseMetricCard
        title="TTS 首包延迟 P95"
        value="218"
        unit="ms"
        trendText="-12%"
        trendSeverity="healthy"
        series={[260, 248, 240, 225, 218]}
        sloThreshold={300}
        sloNote="目标 <= 300 ms"
      />,
    );

    expect(screen.getByText("218")).toBeInTheDocument();
    expect(container.querySelector("svg path")).not.toBeNull();
    expect(container.querySelector("svg line")).not.toBeNull();

    rerender(
      <EnterpriseMetricCard
        title="实时活跃并发"
        value={null}
        state="contract"
        emptyText="待接入聚合遥测读源"
      />,
    );
    expect(screen.getByText("待接入聚合遥测读源")).toBeInTheDocument();
    expect(screen.getByText("契约已交付")).toBeInTheDocument();
  });

  it("renders VRAMBudgetGauge with honest unobserved state when hardware sensor is absent", () => {
    render(
      <VRAMBudgetGauge
        label="计算节点 A"
        observedGb={null}
        declaredGb={18.5}
        budgetGb={32}
        draining
        drainNote="等待 2 路在途合成归零"
      />,
    );
    const meter = screen.getByRole("meter", { name: "计算节点 A" });
    expect(meter).toHaveAttribute("aria-valuetext", expect.stringContaining("实测 未采集"));
    expect(screen.getByText("未采集")).toBeInTheDocument();
    expect(screen.getByText("平滑排水中")).toBeInTheDocument();
  });

  it("marks unsampled AvailabilityHeatStrip days explicitly as missing rather than healthy", () => {
    render(
      <AvailabilityHeatStrip
        sloTargetText="月度 SLO 99.9%"
        errorBudgetRemainingPct={91.4}
        days={[
          { date: "2027-01-01", status: "ok", availabilityPct: 99.98, requestCount: 1200 },
          { date: "2027-01-02", status: "missing", availabilityPct: null, requestCount: null },
        ]}
      />,
    );

    expect(screen.getByText("错误预算剩余 91.4%")).toBeInTheDocument();
    expect(screen.getByLabelText("2027-01-02：未采样")).toHaveAttribute("data-status", "missing");
  });
});

describe("Shared Acoustic Primitives (03, 04, 05, 08)", () => {
  it("scrubs WaveformScrubber via keyboard and enforces two-layer disabled guard", () => {
    const onSeek = vi.fn();
    const onTogglePlay = vi.fn();

    const { rerender } = render(
      <WaveformScrubber
        label="干声裁剪声波"
        peaks={[0.2, 0.5, 0.8, 0.4, 0.9, 0.3]}
        durationMs={15000}
        currentTimeMs={4000}
        trimRangeMs={[800, 14200]}
        onSeek={onSeek}
        onTogglePlay={onTogglePlay}
      />,
    );

    const slider = screen.getByRole("slider", { name: "干声裁剪声波" });
    fireEvent.keyDown(slider, { key: "l" });
    expect(onSeek).toHaveBeenLastCalledWith(7000);
    fireEvent.keyDown(slider, { key: "j" });
    expect(onSeek).toHaveBeenLastCalledWith(1000);
    fireEvent.keyDown(slider, { key: " " });
    expect(onTogglePlay).toHaveBeenCalledTimes(1);
    expect(screen.getByText(/裁剪区间 00:00\.8 — 00:14\.2/)).toBeInTheDocument();

    onSeek.mockClear();
    onTogglePlay.mockClear();
    rerender(
      <WaveformScrubber
        label="干声裁剪声波"
        peaks={[0.2, 0.5, 0.8]}
        durationMs={15000}
        currentTimeMs={4000}
        disabled
        onSeek={onSeek}
        onTogglePlay={onTogglePlay}
      />,
    );
    const playBtn = screen.getByRole<HTMLButtonElement>("button", { name: /开始播放/ });
    expect(playBtn).toBeDisabled();
    playBtn.disabled = false;
    fireEvent.click(playBtn);
    expect(onTogglePlay).not.toHaveBeenCalled();
    expect(invokeReactOnClick(playBtn)).toBe("invoked");
    expect(onTogglePlay).not.toHaveBeenCalled();
  });

  it("updates LiveVUMeter14 bars imperatively with zero React re-renders across audio frames", () => {
    let renderCount = 0;
    const meterRef = createRef<LiveVUMeterHandle>();

    function MeterHarness() {
      renderCount += 1;
      return <LiveVUMeter14 ref={meterRef} active label="麦克风拾音电平" />;
    }

    const { container } = render(<MeterHarness />);
    expect(renderCount).toBe(1);

    for (let i = 0; i < 10; i++) {
      meterRef.current?.pushFrame({
        levels: Array.from({ length: 14 }, (_, idx) => (idx + 1) / 14),
        peakDbtp: -1.8,
        snrDb: 36.5,
        clipped: i === 9,
      });
    }

    expect(renderCount).toBe(1);
    const bars = container.querySelectorAll<HTMLSpanElement>(".ws-vu-bar-fill");
    expect(bars).toHaveLength(14);
    expect(bars[13]?.style.transform).toBe("scaleY(1.000)");
    expect(screen.getByText("-1.8 dBTP · SNR 36.5 dB · 削波警告")).toBeInTheDocument();
    expect(screen.getByRole("meter", { name: "麦克风拾音电平" })).toHaveAttribute(
      "data-clipped",
      "true",
    );
  });

  it("renders deterministic VoicePersonaAvatar SVG and interactive PauseSplitVisualizer", () => {
    const first = render(<VoicePersonaAvatar voiceId="voice-news-01" name="新闻播报女声" />);
    const firstMarkup = first.container.innerHTML;
    expect(screen.getByRole("img", { name: "新闻播报女声" })).toBeInTheDocument();
    first.unmount();

    const second = render(<VoicePersonaAvatar voiceId="voice-news-01" name="新闻播报女声" />);
    expect(second.container.innerHTML).toBe(firstMarkup);
    second.unmount();

    const onAudition = vi.fn();
    render(
      <PauseSplitVisualizer
        thresholdMs={600}
        segments={[
          { id: "s1", text: "各位同事大家好", startMs: 0, endMs: 1400, pauseAfterMs: 320 },
          { id: "s2", text: "现在开始项目评审", startMs: 1720, endMs: 3400, pauseAfterMs: 820 },
        ]}
        onAuditionSegment={onAudition}
      />,
    );

    expect(screen.getByText(/共 2 语段 · 触发切句 1 处/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "处理前原貌" }));
    expect(screen.getByRole("button", { name: "处理前原貌" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: /各位同事大家好/ }));
    expect(onAudition).toHaveBeenCalledWith("s1");
  });
});
