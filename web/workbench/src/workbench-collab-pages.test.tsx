import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { FloatingCaptionBand } from "./components/FloatingCaptionBand";
import type { Contracts, WorkbenchClient } from "./manuscripts/workbench-client";
import { IntranetAssistantInspector, IntranetAssistantPage } from "./pages/IntranetAssistantPage";
import { MeetingAssistantPage } from "./pages/MeetingAssistantPage";
import { RealtimeCaptionInspector } from "./pages/RealtimeCaptionPage";

async function invokeReactOnClick(button: HTMLButtonElement) {
  const key = Object.keys(button).find((name) => name.startsWith("__reactProps$"));
  const props =
    key === undefined
      ? null
      : ((button as unknown as Record<string, { onClick?: (e?: unknown) => unknown } | undefined>)[
          key
        ] ?? null);
  expect(props?.onClick, "控件必须挂着要调的 handler").toBeTypeOf("function");
  await props!.onClick!();
}

const SAMPLE_BOOKMARK: Contracts["MeetingBookmark"] = {
  object: "nexus.meeting_bookmark",
  id: "bm-01",
  meeting_id: "meeting-q1",
  kind: "action_item",
  timestamp_ms: 42000,
  note: "本周五前完成双机显存预算复核",
  utterance_id: null,
  speaker_label: "架构师",
  assignee_label: "基础架构组",
  checked: false,
  created_at: "2027-01-02T10:00:00Z",
  updated_at: "2027-01-02T10:00:00Z",
};

const SAMPLE_MINUTES: Contracts["MeetingStructuredMinutes"] = {
  object: "nexus.meeting_structured_minutes",
  meeting_id: "meeting-q1",
  transcript_id: "tr-q1",
  source_revision: "3",
  llm_summary_status: "disabled",
  minutes_text: null,
  speaker_shares: [
    { speaker: "主讲人 A", duration_ms: 120000, share_ratio: 0.65, turn_count: 8 },
    { speaker: "评审人 B", duration_ms: 65000, share_ratio: 0.35, turn_count: 5 },
  ],
  chapters: [
    { index: 0, title: "集群显存预算校核", start_ms: 0, end_ms: 90000 },
    { index: 1, title: "音色版本治理规范", start_ms: 90000, end_ms: 185000 },
  ],
  decisions: [{ id: "dec-1", summary: "统一启用三栏工作站与单源契约校验", timestamp_ms: 30000 }],
  action_items: [
    {
      id: "act-1",
      bookmark_id: "bm-01",
      text: "完成双机显存预算复核",
      assignee_label: "基础架构组",
      checked: false,
      timestamp_ms: 42000,
    },
  ],
  risks: [{ id: "risk-1", summary: "高并发长音频需开启分级波形概览", timestamp_ms: 120000 }],
  verbatim_quotes: [
    {
      id: "q-1",
      speaker: "主讲人 A",
      text: "所有音频与转写稿必须严格留在企业部署内网，不回退公有云。",
      start_ms: 12000,
      end_ms: 19500,
    },
  ],
};

const SAMPLE_GROUNDED_TURN: Contracts["GroundedAssistantTurn"] = {
  object: "nexus.grounded_assistant_turn",
  turn: {
    object: "nexus.assistant_turn",
    id: "turn-01",
    project_id: "project-demo",
    status: "succeeded",
    input_text: "总结本季度评审核心决议",
    voice: { id: "voice-anchor-01", revision: "1" },
    output_text: "本季度评审已确认统一采用三栏企业工作站与内网隔离部署方案。",
    speech_job_id: null,
    playback_generation: 1,
    error: null,
    created_at: "2027-01-02T10:05:00Z",
    updated_at: "2027-01-02T10:05:10Z",
  },
  knowledge_scopes: ["project_transcripts", "sealed_meetings"],
  citations: [
    {
      source_kind: "meeting",
      resource_id: "meeting-q1",
      title: "季度评审封存纪要",
      snippet: "统一启用三栏工作站与单源契约校验",
      timestamp_ms: 30000,
    },
  ],
};

describe("Wave 5 Component 10 & Screens 15-17 workflows and two-layer guards", () => {
  it("Component 10 FloatingCaptionBand switches sizes and falls back gracefully when Document PiP is absent", () => {
    render(
      <FloatingCaptionBand
        finalizedLine={{
          id: "c1",
          speaker: "主讲人",
          speakerIndex: 1,
          text: "当前内网实时转写通道延迟稳定在 320 毫秒以内。",
          finalized: true,
          timestampLabel: "00:12",
        }}
        partialLine={{
          id: "c2",
          speaker: "评审人",
          speakerIndex: 2,
          text: "请记录这条待办事项",
          finalized: false,
        }}
      />,
    );

    expect(screen.getByText("当前内网实时转写通道延迟稳定在 320 毫秒以内。")).toBeInTheDocument();
    expect(screen.getByText("流式识别中")).toBeInTheDocument();

    const stageBtn = screen.getByRole("button", { name: "演讲级" });
    fireEvent.click(stageBtn);
    expect(stageBtn).toHaveAttribute("aria-pressed", "true");

    // In jsdom documentPictureInPicture is unavailable -> graceful fallback to in-page pinned mode.
    fireEvent.click(screen.getByRole("button", { name: "尝试弹出独立窗" }));
    expect(screen.getByRole("status")).toHaveTextContent("回退为页内置顶字幕带");
    expect(screen.getByRole("button", { name: "取消页内置顶" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("Screen 15 RealtimeCaptionInspector enforces two-layer guard & IME-safe Enter submit", async () => {
    const createMeetingBookmark = vi.fn().mockResolvedValue(SAMPLE_BOOKMARK);
    const meetingBookmarks = vi.fn().mockResolvedValue({
      object: "list",
      data: [SAMPLE_BOOKMARK],
    });
    const workbench = {
      createMeetingBookmark,
      meetingBookmarks,
    } as unknown as WorkbenchClient;
    const onCreated = vi.fn();

    render(
      <RealtimeCaptionInspector
        workbench={workbench}
        bookmarks={[]}
        onBookmarksLoaded={vi.fn()}
        onBookmarkCreated={onCreated}
      />,
    );

    // Zero API requests on mount.
    expect(meetingBookmarks).not.toHaveBeenCalled();
    expect(createMeetingBookmark).not.toHaveBeenCalled();

    const submit = screen.getByRole<HTMLButtonElement>("button", { name: "写入会中速记" });
    expect(submit).toBeDisabled();
    // Layer 1
    submit.disabled = false;
    fireEvent.click(submit);
    expect(createMeetingBookmark).not.toHaveBeenCalled();
    // Layer 2: direct React handler invocation
    await act(async () => {
      await invokeReactOnClick(submit);
    });
    expect(createMeetingBookmark).not.toHaveBeenCalled();
    submit.disabled = true;

    fireEvent.change(screen.getByLabelText("目标会议编号"), {
      target: { value: "meeting-q1" },
    });
    const textarea = screen.getByLabelText(/速记正文/);
    fireEvent.change(textarea, { target: { value: "完成显存预算复核" } });

    // IME composing Enter must NOT submit prematurely.
    const composingEvent = new KeyboardEvent("keydown", {
      key: "Enter",
      bubbles: true,
      cancelable: true,
    });
    Object.defineProperty(composingEvent, "isComposing", { value: true });
    textarea.dispatchEvent(composingEvent);
    expect(createMeetingBookmark).not.toHaveBeenCalled();

    // Explicit click submits once.
    expect(submit).toBeEnabled();
    await act(async () => {
      fireEvent.click(submit);
      await Promise.resolve();
    });
    expect(createMeetingBookmark).toHaveBeenCalledTimes(1);
    expect(onCreated).toHaveBeenCalledWith(SAMPLE_BOOKMARK);
  });

  it("Screen 16 MeetingAssistantPage loads structured minutes only on explicit click and toggles action items", async () => {
    const structuredMinutes = vi.fn().mockResolvedValue(SAMPLE_MINUTES);
    const updateMeetingBookmark = vi.fn().mockResolvedValue({ ...SAMPLE_BOOKMARK, checked: true });
    const workbench = {
      structuredMinutes,
      updateMeetingBookmark,
    } as unknown as WorkbenchClient;
    const onLoaded = vi.fn();
    const onAudition = vi.fn();

    const { rerender } = render(
      <MeetingAssistantPage
        workbench={workbench}
        structured={null}
        onStructuredLoaded={onLoaded}
        onAuditionTrack={onAudition}
      />,
    );

    expect(structuredMinutes).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText(/会议编号/), { target: { value: "meeting-q1" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "读取结构化纪要" }));
      await Promise.resolve();
    });
    expect(structuredMinutes).toHaveBeenCalledWith("meeting-q1");
    expect(onLoaded).toHaveBeenCalledWith(SAMPLE_MINUTES);

    rerender(
      <MeetingAssistantPage
        workbench={workbench}
        structured={SAMPLE_MINUTES}
        onStructuredLoaded={onLoaded}
        onAuditionTrack={onAudition}
      />,
    );

    expect(screen.getByText("内网 LLM 已关闭（离线统计完整可用）")).toBeInTheDocument();
    expect(screen.getByText("集群显存预算校核")).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole("checkbox"));
      await Promise.resolve();
    });
    expect(updateMeetingBookmark).toHaveBeenCalledWith("meeting-q1", "bm-01", { checked: true });

    fireEvent.click(screen.getByRole("button", { name: /集群显存预算校核/ }));
    expect(onAudition).toHaveBeenCalledTimes(1);
  });

  it("Screen 17 IntranetAssistantPage enforces isolation banner, two-layer guards on submit/barge-in/handoff, and 1-click dubbing handoff", async () => {
    const createGroundedAssistantTurn = vi.fn().mockResolvedValue(SAMPLE_GROUNDED_TURN);
    const cancelAssistantTurn = vi.fn();
    const handoffAssistantTurnToDubbing = vi.fn().mockResolvedValue({
      script: {
        object: "nexus.dubbing_script",
        id: "script-handoff-1",
        project_id: "project-demo",
        title: "内网助手草稿",
        status: "draft",
        revision: "1",
        created_at: "2027-01-02T10:10:00Z",
        updated_at: "2027-01-02T10:10:00Z",
      },
      segments: [],
    });
    const workbench = {
      createGroundedAssistantTurn,
      cancelAssistantTurn,
      handoffAssistantTurnToDubbing,
    } as unknown as WorkbenchClient;
    const onHandoff = vi.fn();

    const pendingTurn: Contracts["GroundedAssistantTurn"] = {
      ...SAMPLE_GROUNDED_TURN,
      turn: {
        ...SAMPLE_GROUNDED_TURN.turn,
        id: "turn-pending",
        status: "queued",
        output_text: null,
      },
    };

    const { rerender } = render(
      <>
        <IntranetAssistantPage
          workbench={workbench}
          projectId=""
          voiceId="voice-anchor-01"
          voiceRevision="1"
          scopes={["project_transcripts", "sealed_meetings"]}
          turns={[pendingTurn]}
          onTurnAdded={vi.fn()}
          onTurnUpdated={vi.fn()}
          onHandoffToDubbing={onHandoff}
        />
        <IntranetAssistantInspector
          projectId=""
          onProjectIdChange={vi.fn()}
          voiceId="voice-anchor-01"
          onVoiceIdChange={vi.fn()}
          voiceRevision="1"
          onVoiceRevisionChange={vi.fn()}
          scopes={["project_transcripts"]}
          onToggleScope={vi.fn()}
        />
      </>,
    );

    expect(screen.getByRole("note", { name: "严格内网隔离声明" })).toHaveTextContent("零公网回退");

    // Submit button two-layer guard when projectId/prompt empty.
    const submitBtn = screen.getByRole<HTMLButtonElement>("button", { name: "提交内网溯源问答" });
    expect(submitBtn).toBeDisabled();
    submitBtn.disabled = false;
    fireEvent.click(submitBtn);
    await act(async () => {
      await invokeReactOnClick(submitBtn);
    });
    expect(createGroundedAssistantTurn).not.toHaveBeenCalled();

    // Handoff button two-layer guard while turn is queued (no output_text yet).
    const handoffBtn = screen.getByRole<HTMLButtonElement>("button", {
      name: "转交配音台（11）",
    });
    expect(handoffBtn).toBeDisabled();
    handoffBtn.disabled = false;
    fireEvent.click(handoffBtn);
    await act(async () => {
      await invokeReactOnClick(handoffBtn);
    });
    expect(handoffAssistantTurnToDubbing).not.toHaveBeenCalled();

    // Once succeeded with output_text, 1-click handoff invokes API & callback.
    rerender(
      <IntranetAssistantPage
        workbench={workbench}
        projectId="project-demo"
        voiceId="voice-anchor-01"
        voiceRevision="1"
        scopes={["project_transcripts", "sealed_meetings"]}
        turns={[SAMPLE_GROUNDED_TURN]}
        onTurnAdded={vi.fn()}
        onTurnUpdated={vi.fn()}
        onHandoffToDubbing={onHandoff}
      />,
    );

    // Barge-in is disabled when no turn is queued/running (two-layer guard).
    const bargeBtn = screen.getByRole<HTMLButtonElement>("button", {
      name: "语音打断（Barge-in）",
    });
    expect(bargeBtn).toBeDisabled();
    bargeBtn.disabled = false;
    fireEvent.click(bargeBtn);
    await act(async () => {
      await invokeReactOnClick(bargeBtn);
    });
    expect(cancelAssistantTurn).not.toHaveBeenCalled();

    const readyHandoff = screen.getByRole<HTMLButtonElement>("button", {
      name: "转交配音台（11）",
    });
    expect(readyHandoff).toBeEnabled();
    await act(async () => {
      fireEvent.click(readyHandoff);
      await Promise.resolve();
    });
    expect(handoffAssistantTurnToDubbing).toHaveBeenCalledTimes(1);
    expect(onHandoff).toHaveBeenCalledTimes(1);
  });
});
