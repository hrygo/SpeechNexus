import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type {
  AcousticPreflightReport,
  AcousticVoiceApi,
  VoiceFamilyV2,
} from "./api/workbench-studio-client";
import { VoiceCloneInspector, VoiceCloneStudioPage } from "./pages/VoiceCloneStudioPage";
import { VoiceDesignInspector } from "./pages/VoiceDesignStudioPage";
import { SharedVoicesInspector, SharedVoicesPage } from "./pages/SharedVoicesPage";

function invokeReactOnClick(button: HTMLButtonElement): Promise<void> | void {
  const key = Object.keys(button).find((name) => name.startsWith("__reactProps$"));
  const props =
    key === undefined
      ? null
      : ((button as unknown as Record<string, { onClick?: () => unknown } | undefined>)[key] ??
        null);
  expect(
    props?.onClick,
    "button must expose React onClick handler for layer-2 guard proof",
  ).toBeTypeOf("function");
  return props!.onClick!() as Promise<void> | void;
}

const PASSING_REPORT: AcousticPreflightReport = {
  object: "nexus.acoustic_preflight",
  asset_id: "asset-dry-voice-01",
  duration_ms: 15200,
  sample_rate_hz: 24000,
  channels: 1,
  overall_status: "pass",
  metrics: {
    snr_db: 38.4,
    peak_dbtp: -3.2,
    rt60_s: 0.18,
    rt60_status: "measured",
    speech_ratio: 0.94,
    clipping_detected: false,
  },
  checks: {
    snr_passed: true,
    peak_passed: true,
    rt60_passed: true,
    speech_ratio_passed: true,
  },
  suggested_trim_ms: { start_ms: 800, end_ms: 14900 },
  acoustic_profile: { warmth: 0.82, brightness: 0.71, pace: 0.63 },
  waveform_peaks: [0.2, 0.4, 0.7, 0.6, 0.8, 0.5, 0.3],
};

const SAMPLE_FAMILY: VoiceFamilyV2 = {
  object: "nexus.voice_family",
  voice_id: "voice-anchor-01",
  display_name: "稳重播音男声",
  source_type: "designed",
  active_revision: "2",
  languages: ["zh-CN"],
  audio_formats: ["wav"],
  revisions: [
    {
      revision: "2",
      revision_id: "vrev-2",
      selected: true,
      status: "published",
      published_at: "2027-01-02T08:00:00Z",
      retired_at: null,
    },
    {
      revision: "1",
      revision_id: "vrev-1",
      selected: false,
      status: "published",
      published_at: "2027-01-01T08:00:00Z",
      retired_at: null,
    },
  ],
};

function stubAcousticApi(overrides: Partial<AcousticVoiceApi> = {}) {
  const runAcousticPreflight = vi.fn().mockResolvedValue(PASSING_REPORT);
  const listVoiceFamiliesV2 = vi.fn().mockResolvedValue({
    object: "nexus.list" as const,
    data: [SAMPLE_FAMILY],
    has_more: false,
    next_cursor: null,
  });
  const activateVoiceRevision = vi.fn().mockResolvedValue({
    object: "nexus.voice_activation" as const,
    voice_id: "voice-anchor-01",
    active_revision: "1",
    previous_active_revision: "2",
    revision_id: "vrev-1",
    updated_at: "2027-01-02T09:00:00Z",
    replayed: false,
  });
  const api: AcousticVoiceApi = {
    runAcousticPreflight,
    listVoiceFamiliesV2,
    activateVoiceRevision,
    ...overrides,
  };
  return { api, runAcousticPreflight, listVoiceFamiliesV2, activateVoiceRevision };
}

describe("Workbench creation screens (12-14) two-layer disabled guards & workflows", () => {
  it("Screen 12 VoiceDesignInspector enforces both DOM disabled and application handler guard", async () => {
    const onPublish = vi.fn();
    render(
      <VoiceDesignInspector
        selectedCandidateId={null}
        compareIds={[]}
        onPublishCandidate={onPublish}
      />,
    );

    const publish = screen.getByRole<HTMLButtonElement>("button", { name: "验证并发布不可变 v1" });
    // Layer 0 (Presentation)
    expect(publish).toBeDisabled();
    // Layer 1 (Strip disabled attribute + click)
    publish.disabled = false;
    fireEvent.click(publish);
    expect(onPublish).toHaveBeenCalledTimes(0);
    // Layer 2 (Direct React __reactProps$.onClick invocation)
    await act(async () => {
      await invokeReactOnClick(publish);
    });
    expect(onPublish).toHaveBeenCalledTimes(0);
  });

  it("Screen 13 VoiceCloneInspector enforces two-layer guard until preflight passes AND consent is checked", async () => {
    const onSubmit = vi.fn();
    const { rerender } = render(<VoiceCloneInspector report={null} onSubmitClone={onSubmit} />);

    const submit = screen.getByRole<HTMLButtonElement>("button", { name: "确认授权并提交克隆" });
    expect(submit).toBeDisabled();
    submit.disabled = false;
    fireEvent.click(submit);
    await act(async () => {
      await invokeReactOnClick(submit);
    });
    expect(onSubmit).toHaveBeenCalledTimes(0);

    // Passing preflight alone (without consent checkbox) still blocks both layers.
    submit.disabled = true;
    rerender(<VoiceCloneInspector report={PASSING_REPORT} onSubmitClone={onSubmit} />);
    expect(submit).toBeDisabled();
    submit.disabled = false;
    fireEvent.click(submit);
    await act(async () => {
      await invokeReactOnClick(submit);
    });
    expect(onSubmit).toHaveBeenCalledTimes(0);
    submit.disabled = true;

    // Checking consent enables submission.
    fireEvent.click(screen.getByRole("checkbox"));
    expect(submit).toBeEnabled();
    fireEvent.click(submit);
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith(
      expect.objectContaining({ assetId: "asset-dry-voice-01", consentAttested: true }),
    );
  });

  it("Screen 13 VoiceCloneStudioPage runs acoustic preflight on explicit click only", async () => {
    const { api, runAcousticPreflight } = stubAcousticApi();
    const onReport = vi.fn();
    render(<VoiceCloneStudioPage acousticApi={api} report={null} onReportChange={onReport} />);
    expect(runAcousticPreflight).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "执行声学健康预检" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(runAcousticPreflight).toHaveBeenCalledTimes(1);
    expect(onReport).toHaveBeenCalledWith(PASSING_REPORT);
  });

  it("Screen 14 SharedVoicesInspector enforces two-layer guard on active revision and performs v2 -> v1 rollback", async () => {
    const { api, activateVoiceRevision } = stubAcousticApi();
    const onActivated = vi.fn();
    render(
      <SharedVoicesInspector
        acousticApi={api}
        family={SAMPLE_FAMILY}
        drawerOpen={false}
        onToggleDrawer={vi.fn()}
        onFamilyActivated={onActivated}
      />,
    );

    const activeBtn = screen.getByRole<HTMLButtonElement>("button", { name: "当前默认版本" });
    expect(activeBtn).toBeDisabled();
    activeBtn.disabled = false;
    fireEvent.click(activeBtn);
    await act(async () => {
      await invokeReactOnClick(activeBtn);
    });
    expect(activateVoiceRevision).toHaveBeenCalledTimes(0);

    const rollbackBtn = screen.getByRole<HTMLButtonElement>("button", { name: "回滚为 v1" });
    expect(rollbackBtn).toBeEnabled();
    fireEvent.click(rollbackBtn);
    await act(async () => {
      await Promise.resolve();
    });
    expect(activateVoiceRevision).toHaveBeenCalledTimes(1);
    expect(onActivated).toHaveBeenCalledWith("voice-anchor-01", "1");
  });

  it("Screen 14 SharedVoicesPage loads v2 voice families only on explicit user click", async () => {
    const { api, listVoiceFamiliesV2 } = stubAcousticApi();
    const onLoaded = vi.fn();
    render(
      <SharedVoicesPage
        acousticApi={api}
        families={[]}
        selectedVoiceId={null}
        onFamiliesLoaded={onLoaded}
        onSelectVoice={vi.fn()}
      />,
    );
    expect(listVoiceFamiliesV2).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "读取共享音色库" }));
    await act(async () => {
      await Promise.resolve();
    });
    expect(listVoiceFamiliesV2).toHaveBeenCalledTimes(1);
    expect(onLoaded).toHaveBeenCalledWith([SAMPLE_FAMILY]);
  });
});
