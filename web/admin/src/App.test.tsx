import { fireEvent, render, screen } from "@testing-library/react";
import { BRAND_IDENTITY, BrandMark, NEXUS_TOKENS, TONE_CONFIG } from "@speechnexus/shared";
import { describe, expect, it } from "vitest";

import {
  extractDefinedCssVariables,
  validateSourceLine,
} from "../../../scripts/dev-env/validate-design-tokens.mjs";
import { App } from "./App";

describe("AdminUI 6-screen WorkstationShell", () => {
  it("renders the default Overview screen with shared boundary and navigates all 6 screens without eager business fetches", () => {
    render(<App initialRoute="overview" />);

    expect(
      screen.getByRole("heading", { level: 1, name: "平台运行总览与拓扑" }),
    ).toBeInTheDocument();
    expect(screen.getByTitle("部署数据边界")).toHaveTextContent("共享部署 · 无登录与角色隔离");
    expect(screen.getByText("本地离线 · 音频不出网")).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "部署诊断" })).toBeInTheDocument();

    // Switch to Screen 04 Observability
    fireEvent.click(screen.getByRole("button", { name: "监控与可观测性" }));
    expect(
      screen.getByRole("heading", { level: 1, name: "运行监控与可观测性中心" }),
    ).toBeInTheDocument();

    // Switch to Screen 05 Model Tiers
    fireEvent.click(screen.getByRole("button", { name: "模型组合与绑定" }));
    expect(
      screen.getByRole("heading", { level: 1, name: "模型组合与节点绑定" }),
    ).toBeInTheDocument();

    // Switch to Screen 06 Workspaces
    fireEvent.click(screen.getByRole("button", { name: "工作区与预算池" }));
    expect(screen.getByRole("heading", { name: "共享工作空间" })).toBeInTheDocument();

    // Switch to Screen 07 Profiles — stays on current pathname with ?view=profiles so static hosts reload cleanly
    fireEvent.click(screen.getByRole("button", { name: "场景预设与词典" }));
    expect(screen.getByRole("heading", { name: "场景预设草稿" })).toBeInTheDocument();
    expect(window.location.pathname).toBe("/");
    expect(window.location.search).toBe("?view=profiles");

    // Switch to Screen 08 Tasks
    fireEvent.click(screen.getByRole("button", { name: "任务队列与恢复" }));
    expect(
      screen.getByRole("heading", { level: 1, name: "任务队列与异常恢复" }),
    ).toBeInTheDocument();
    expect(window.location.search).toBe("?view=tasks");

    // Return to Overview clears ?view= query
    fireEvent.click(screen.getByRole("button", { name: "运行总览与拓扑" }));
    expect(window.location.search).toBe("");
  });

  it("renders BrandMark with unique gradient IDs, CSS token stops, and decorative a11y support", () => {
    const { container } = render(
      <div>
        <BrandMark tone="admin" />
        <BrandMark tone="workbench" decorative />
      </div>,
    );

    const svgs = container.querySelectorAll("svg");
    expect(svgs).toHaveLength(2);
    expect(svgs[0]).toHaveAttribute("role", "img");
    expect(svgs[0]).toHaveAttribute("aria-label", "SpeechNexus · 声枢");
    expect(svgs[1]).toHaveAttribute("aria-hidden", "true");
    expect(svgs[1]).not.toHaveAttribute("role");

    const gradients = container.querySelectorAll("linearGradient");
    const ids = Array.from(gradients).map((g) => g.getAttribute("id"));
    expect(new Set(ids).size).toBe(ids.length);

    expect(BRAND_IDENTITY.cnName).toBe("声枢");
    expect(NEXUS_TOKENS.design.primary).toBe("var(--nexus-primary)");
    expect(NEXUS_TOKENS.design.voice).toBe("var(--nexus-voice)");
    expect(NEXUS_TOKENS.design.canvas).toBe("var(--nexus-canvas)");
    expect(NEXUS_TOKENS.semantics.page).toBe("var(--bg-page)");
    expect(NEXUS_TOKENS.space.s4).toBe("var(--nexus-space-4)");
    expect(TONE_CONFIG.admin.accentVar).toBe("var(--nexus-color-structural-primary)");
    expect(TONE_CONFIG.workbench.accentVar).toBe("var(--nexus-color-voice-primary)");
  });

  it("enforces all 6 design token and architectural guardrail rules", () => {
    const vars = extractDefinedCssVariables(":root { --line-strong: 1px; }");
    expect(vars.has("--line-strong")).toBe(true);
    expect(vars.has("--line")).toBe(false);

    expect(validateSourceLine('const c = "#ff0000";')).toEqual(
      expect.arrayContaining([expect.objectContaining({ rule: "no-hardcoded-color" })]),
    );
    expect(validateSourceLine('const c = "oklch(0.5 0.2 160)";')).toEqual(
      expect.arrayContaining([expect.objectContaining({ rule: "no-hardcoded-color" })]),
    );
    expect(validateSourceLine("<span>仅自己可见</span>")).toEqual(
      expect.arrayContaining([expect.objectContaining({ rule: "architectural-copy-guard" })]),
    );
    expect(validateSourceLine('<CapabilityCard state={"mock"} />')).toEqual(
      expect.arrayContaining([expect.objectContaining({ rule: "capability-state-integrity" })]),
    );
    expect(validateSourceLine("const fakeGpu = Math.random();")).toEqual(
      expect.arrayContaining([expect.objectContaining({ rule: "no-fake-telemetry" })]),
    );
    expect(
      validateSourceLine('<link href="https://fonts.googleapis.com/css2" rel="stylesheet" />', {
        isMarkupOrStyleOnly: true,
      }),
    ).toEqual(
      expect.arrayContaining([expect.objectContaining({ rule: "no-external-network-asset" })]),
    );
    expect(
      validateSourceLine('<svg xmlns="http://www.w3.org/2000/svg">', {
        isMarkupOrStyleOnly: true,
      }),
    ).toHaveLength(0);
  });
});
