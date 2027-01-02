import { lazy, Suspense, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  ContractIdentityAlert,
  DeletionPreflightDrawer,
  SidebarStatusCard,
  WorkstationShell,
  type CommandItem,
  type WorkstationNavItem,
  type WorkstationSurfaceLink,
} from "@speechnexus/shared";
import {
  AcousticVoiceClient,
  type AcousticPreflightReport,
  type AcousticVoiceApi,
  type VoiceFamilyV2,
} from "./api/workbench-studio-client";
import { type CaptionEntry, type CaptionSize } from "./components/FloatingCaptionBand";
import { TransportDock, type TransportDockTrack } from "./components/TransportDock";
import { WorkbenchClient, type Contracts } from "./manuscripts/workbench-client";
import {
  DubbingStudioInspector,
  DubbingStudioPage,
  type DubbingStudioMode,
} from "./pages/DubbingStudioPage";
import { FileAsrInspector, FileAsrPage } from "./pages/FileAsrPage";
import {
  IntranetAssistantInspector,
  IntranetAssistantPage,
  type KnowledgeScope,
} from "./pages/IntranetAssistantPage";
import { MeetingAssistantInspector, MeetingAssistantPage } from "./pages/MeetingAssistantPage";
import { OverviewInspector, OverviewProjectsPage } from "./pages/OverviewProjectsPage";
import { RealtimeCaptionInspector, RealtimeCaptionPage } from "./pages/RealtimeCaptionPage";
import { SharedVoicesInspector, SharedVoicesPage } from "./pages/SharedVoicesPage";
import { VoiceCloneInspector, VoiceCloneStudioPage } from "./pages/VoiceCloneStudioPage";
import { VoiceDesignInspector, VoiceDesignStudioPage } from "./pages/VoiceDesignStudioPage";

import "./workbench-workstation.css";

const RealtimeHost = lazy(() => import("./realtime/RealtimeHost"));
const MeetingHost = lazy(() => import("./meetings/MeetingHost"));
const AssistantHost = lazy(() => import("./assistant/AssistantHost"));
const DeletionPreflightPanel = lazy(() => import("./deletions/DeletionPreflightPanel"));

export type WorkbenchRouteId =
  | "overview"
  | "asr"
  | "tts"
  | "voice-design"
  | "voice-clone"
  | "voices"
  | "realtime"
  | "meetings"
  | "assistant";

interface WorkbenchRouteMeta {
  readonly id: WorkbenchRouteId;
  readonly label: string;
  readonly title: string;
  readonly subtitle: string;
  readonly inspectorTitle: string;
  readonly group: string;
  readonly accent: "structural" | "voice";
  readonly keywords: readonly string[];
}

const WORKBENCH_ROUTES: readonly WorkbenchRouteMeta[] = [
  {
    id: "overview",
    label: "创作总览",
    title: "创作总览与项目作品库",
    subtitle: "团队共享作品快捷入口、近 7 日创作趋势、稿件修订与安全删除预检。",
    inspectorTitle: "作品版本与删除预检",
    group: "创作与作品",
    accent: "structural",
    keywords: ["overview", "projects", "manuscripts", "总览", "作品", "项目", "稿件", "删除"],
  },
  {
    id: "asr",
    label: "文件转写",
    title: "录音文件转写与多轨声波校对",
    subtitle: "72 柱主声波、多说话人 DAW 轨、交叉发言警示与低置信词级校对。",
    inspectorTitle: "声纹合并与校对速查",
    group: "创作与作品",
    accent: "structural",
    keywords: ["asr", "transcript", "daw", "文件转写", "录音", "校对", "说话人"],
  },
  {
    id: "tts",
    label: "配音台",
    title: "配音台 · 分段精修与成品导出",
    subtitle:
      "段落积木式精修（多音字/停顿/重音/单段 Take）、单次与实时配音及 WAV/MP3/M4A + SRT 导出。",
    inspectorTitle: "音色韵律与导出配置",
    group: "音色与配音",
    accent: "voice",
    keywords: ["tts", "dubbing", "srt", "配音台", "分段配音", "实时配音", "文本配音"],
  },
  {
    id: "voice-design",
    label: "音色设计",
    title: "音色设计工坊",
    subtitle: "自然语言描述生成四候选与三维声学特征比选，经全新业务句 A/B 复验后发布不可变 v1。",
    inspectorTitle: "A/B 泛化复验与发布",
    group: "音色与配音",
    accent: "voice",
    keywords: ["voice-design", "design", "音色设计", "四候选", "A/B"],
  },
  {
    id: "voice-clone",
    label: "音色克隆",
    title: "音色克隆工坊",
    subtitle: "引导朗读/上传干声、14 柱实时拾音电平、静音裁剪与 4 宫格声学健康预检。",
    inspectorTitle: "对齐复验与本人授权",
    group: "音色与配音",
    accent: "voice",
    keywords: ["voice-clone", "clone", "preflight", "音色克隆", "声学预检", "SNR"],
  },
  {
    id: "voices",
    label: "共享音色库",
    title: "共享音色库与版本治理",
    subtitle: "团队共享音色画像网格、自定义台词试听、不可变版本时间轴与 v2 → v1 原子回滚。",
    inspectorTitle: "版本时间轴与安全删除",
    group: "音色与配音",
    accent: "voice",
    keywords: ["voices", "catalogue", "rollback", "音色库", "版本回滚"],
  },
  {
    id: "realtime",
    label: "实时字幕",
    title: "实时会议字幕与悬浮字幕带",
    subtitle: "低延迟实时转写流、麦克风采集授权与会话中断安全释放。",
    inspectorTitle: "实时会话边界说明",
    group: "实时与协作",
    accent: "structural",
    keywords: ["realtime", "caption", "实时字幕", "麦克风"],
  },
  {
    id: "meetings",
    label: "会议助手",
    title: "会议助手 · 说话人分布与纪要",
    subtitle: "会议稿封存、结构化纪要生成与离线可复核归档记录。",
    inspectorTitle: "会议封存与纪要边界",
    group: "实时与协作",
    accent: "structural",
    keywords: ["meetings", "minutes", "会议助手", "会议记录", "纪要"],
  },
  {
    id: "assistant",
    label: "语音助手",
    title: "内网智能语音问答助手",
    subtitle: "严格封闭于企业部署网络，仅消费服务端配置的内网模型并支持三态诚实退化。",
    inspectorTitle: "内网隔离与能力边界",
    group: "实时与协作",
    accent: "structural",
    keywords: ["assistant", "qa", "语音助手", "内网问答"],
  },
];

function resolveRouteFromLocation(): WorkbenchRouteId {
  if (typeof window === "undefined") return "overview";
  const params = new URLSearchParams(window.location.search);
  const queryView = params.get("view");
  const normalizedPath = window.location.pathname
    .replace(/^\/workbench(?=\/|$)/, "")
    .replace(/\/+$/, "");
  const candidate = (queryView ?? normalizedPath.replace(/^\//, "")).toLowerCase();
  const matched = WORKBENCH_ROUTES.find((item) => item.id === candidate);
  return matched ? matched.id : "overview";
}

function navIcon(id: WorkbenchRouteId) {
  switch (id) {
    case "overview":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect x="2" y="2" width="5" height="5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
          <rect x="9" y="2" width="5" height="5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
          <rect x="2" y="9" width="5" height="5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
          <rect x="9" y="9" width="5" height="5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
        </svg>
      );
    case "asr":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M2.5 8h2l1.3-3.5 2.1 7 1.8-5 1.3 1.5h2.5"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case "tts":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M3 5.5h3l3.5-2.5v10L6 10.5H3v-5Z"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinejoin="round"
          />
          <path
            d="M12 5.5a3 3 0 0 1 0 5"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
        </svg>
      );
    case "voice-design":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="8" cy="8" r="5.5" stroke="currentColor" strokeWidth="1.4" />
          <path
            d="M5.5 8h5M8 5.5v5"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
        </svg>
      );
    case "voice-clone":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect x="6" y="2.5" width="4" height="7" rx="2" stroke="currentColor" strokeWidth="1.4" />
          <path
            d="M3.5 8.5a4.5 4.5 0 0 0 9 0M8 13v1.5"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
        </svg>
      );
    case "voices":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="6" cy="8" r="3.5" stroke="currentColor" strokeWidth="1.4" />
          <path
            d="M11 4.5a4.5 4.5 0 0 1 0 7"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
        </svg>
      );
    case "realtime":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect
            x="2"
            y="3.5"
            width="12"
            height="9"
            rx="1.5"
            stroke="currentColor"
            strokeWidth="1.4"
          />
          <path
            d="M4.5 7.5h4.5M4.5 10h7"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
        </svg>
      );
    case "meetings":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect
            x="2.5"
            y="2.5"
            width="11"
            height="11"
            rx="1.5"
            stroke="currentColor"
            strokeWidth="1.4"
          />
          <path
            d="M5 6h6M5 9h6M5 11.5h3.5"
            stroke="currentColor"
            strokeWidth="1.3"
            strokeLinecap="round"
          />
        </svg>
      );
    case "assistant":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M3 4.5h10v6.5H7.5L4.5 13.5V11H3V4.5Z"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinejoin="round"
          />
        </svg>
      );
  }
}

export interface AppProps {
  workbench?: WorkbenchClient;
  acousticApi?: AcousticVoiceApi;
  initialRoute?: WorkbenchRouteId;
}

export function App({ workbench: providedWorkbench, acousticApi, initialRoute }: AppProps = {}) {
  const [workbench] = useState(() => providedWorkbench ?? new WorkbenchClient());
  const resolvedAcousticApi = useMemo(
    () => acousticApi ?? new AcousticVoiceClient(),
    [acousticApi],
  );

  const [route, setRoute] = useState<WorkbenchRouteId>(
    () => initialRoute ?? resolveRouteFromLocation(),
  );
  const [speechSource, setSpeechSource] = useState<
    Extract<Contracts["TranscriptCreateRequest"]["source"], { kind: "speech_artifact" }> | undefined
  >();

  // Lazy mount flags so inactive stateful hosts retain tab recovery state while active=false halts media.
  const [voiceDesignOpened, setVoiceDesignOpened] = useState(() => route === "voice-design");
  const [realtimeOpened, setRealtimeOpened] = useState(() => route === "realtime");
  const [meetingOpened, setMeetingOpened] = useState(() => route === "meetings");
  const [assistantOpened, setAssistantOpened] = useState(() => route === "assistant");
  const [manuscriptsOpen, setManuscriptsOpen] = useState(false);

  // Shared screen & inspector state across Screens 09-17.
  const [overviewDeletionOpen, setOverviewDeletionOpen] = useState(false);
  const [voicesDeletionOpen, setVoicesDeletionOpen] = useState(false);
  const [deletionEverOpened, setDeletionEverOpened] = useState(false);
  const [dubbingMode, setDubbingMode] = useState<DubbingStudioMode>("segments");
  const [dubbingVoiceId, setDubbingVoiceId] = useState("voice-anchor-01");
  const [dubbingRate, setDubbingRate] = useState(1.0);
  const [dubbingStability, setDubbingStability] = useState(0.75);
  const [dubbingFormat, setDubbingFormat] = useState<"wav" | "mp3" | "m4a">("wav");
  const [designCandidateId, setDesignCandidateId] = useState<string | null>(null);
  const [designCompareIds, setDesignCompareIds] = useState<readonly string[]>([]);
  const [cloneReport, setCloneReport] = useState<AcousticPreflightReport | null>(null);
  const [voiceFamilies, setVoiceFamilies] = useState<readonly VoiceFamilyV2[]>([]);
  const [selectedFamilyId, setSelectedFamilyId] = useState<string | null>(null);
  const [captionFinalized, setCaptionFinalized] = useState<CaptionEntry | null>(null);
  const [captionPartial] = useState<CaptionEntry | null>(null);
  const [captionSize, setCaptionSize] = useState<CaptionSize>("standard");
  const [captionPinned, setCaptionPinned] = useState(false);
  const [realtimeBookmarks, setRealtimeBookmarks] = useState<
    readonly Contracts["MeetingBookmark"][]
  >([]);
  const [structuredMinutes, setStructuredMinutes] = useState<
    Contracts["MeetingStructuredMinutes"] | null
  >(null);
  const [assistantProjectId, setAssistantProjectId] = useState("");
  const [assistantVoiceId, setAssistantVoiceId] = useState("voice-anchor-01");
  const [assistantVoiceRevision, setAssistantVoiceRevision] = useState("1");
  const [assistantScopes, setAssistantScopes] = useState<readonly KnowledgeScope[]>([
    "project_transcripts",
    "sealed_meetings",
  ]);
  const [groundedTurns, setGroundedTurns] = useState<readonly Contracts["GroundedAssistantTurn"][]>(
    [],
  );

  // Persistent bottom 48px TransportDock state.
  const [dockTrack, setDockTrack] = useState<TransportDockTrack>({
    title: "当前未选择试听片段",
    sourceLabel: "智能语音工作台",
    durationMs: 18000,
  });
  const [dockTimeMs, setDockTimeMs] = useState(0);
  const [dockPlaying, setDockPlaying] = useState(false);
  const [dockRate, setDockRate] = useState(1.0);
  const [dockVolume, setDockVolume] = useState(80);

  const navigate = useCallback((next: WorkbenchRouteId) => {
    if (next === "voice-design") setVoiceDesignOpened(true);
    if (next === "realtime") setRealtimeOpened(true);
    if (next === "meetings") setMeetingOpened(true);
    if (next === "assistant") setAssistantOpened(true);
    setRoute(next);
    if (typeof window !== "undefined") {
      try {
        const url = new URL(window.location.href);
        if (next === "overview") {
          url.searchParams.delete("view");
        } else {
          url.searchParams.set("view", next);
        }
        window.history.pushState({ route: next }, "", `${url.pathname}${url.search}${url.hash}`);
      } catch {
        // Ignore history restrictions in non-standard test origins.
      }
    }
  }, []);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const onPopState = () => {
      const next = resolveRouteFromLocation();
      if (next === "voice-design") setVoiceDesignOpened(true);
      if (next === "realtime") setRealtimeOpened(true);
      if (next === "meetings") setMeetingOpened(true);
      if (next === "assistant") setAssistantOpened(true);
      setRoute(next);
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const handleAuditionTrack = useCallback(
    (title: string, sourceLabel: string, durationMs: number) => {
      setDockTrack({ title, sourceLabel, durationMs });
      setDockTimeMs(0);
      setDockPlaying(true);
    },
    [],
  );

  const activeMeta = WORKBENCH_ROUTES.find((item) => item.id === route) ?? WORKBENCH_ROUTES[0]!;
  const selectedFamily =
    voiceFamilies.find((item) => item.voice_id === selectedFamilyId) ?? voiceFamilies[0] ?? null;

  const surfaces: readonly WorkstationSurfaceLink[] = useMemo(
    () => [
      { tone: "workbench", label: "智能语音工作台", href: "/", active: true },
      { tone: "admin", label: "平台管理中心", href: "/admin", active: false },
    ],
    [],
  );

  const navItems: readonly WorkstationNavItem[] = useMemo(
    () =>
      WORKBENCH_ROUTES.map((item) => ({
        id: item.id,
        label: item.label,
        group: item.group,
        accent: item.accent,
        active: item.id === route,
        icon: navIcon(item.id),
        onSelect: () => navigate(item.id),
      })),
    [navigate, route],
  );

  const commands: readonly CommandItem[] = useMemo(
    () =>
      WORKBENCH_ROUTES.map((item) => ({
        id: `wb-nav-${item.id}`,
        title: `前往 ${item.label}`,
        description: item.subtitle,
        group: item.group,
        keywords: item.keywords,
        onSelect: () => navigate(item.id),
      })),
    [navigate],
  );

  function renderInspector() {
    const deletionDrawerVisible =
      (route === "overview" && overviewDeletionOpen) || (route === "voices" && voicesDeletionOpen);

    let routeInspector: ReactNode = null;
    switch (route) {
      case "overview":
        routeInspector = (
          <OverviewInspector
            drawerOpen={overviewDeletionOpen}
            onToggleDrawer={() => {
              setDeletionEverOpened(true);
              setOverviewDeletionOpen((prev) => !prev);
            }}
          />
        );
        break;
      case "asr":
        routeInspector = <FileAsrInspector />;
        break;
      case "tts":
        routeInspector = (
          <DubbingStudioInspector
            selectedVoiceId={dubbingVoiceId}
            onVoiceChange={setDubbingVoiceId}
            speakingRate={dubbingRate}
            onRateChange={setDubbingRate}
            prosodyStability={dubbingStability}
            onStabilityChange={setDubbingStability}
            exportFormat={dubbingFormat}
            onFormatChange={setDubbingFormat}
          />
        );
        break;
      case "voice-design":
        routeInspector = (
          <VoiceDesignInspector
            selectedCandidateId={designCandidateId}
            compareIds={designCompareIds}
          />
        );
        break;
      case "voice-clone":
        routeInspector = <VoiceCloneInspector report={cloneReport} />;
        break;
      case "voices":
        routeInspector = (
          <SharedVoicesInspector
            acousticApi={resolvedAcousticApi}
            family={selectedFamily}
            drawerOpen={voicesDeletionOpen}
            onToggleDrawer={() => {
              setDeletionEverOpened(true);
              setVoicesDeletionOpen((prev) => !prev);
            }}
            onFamilyActivated={(voiceId, nextActiveRevision) => {
              setVoiceFamilies((prev) =>
                prev.map((fam) =>
                  fam.voice_id !== voiceId
                    ? fam
                    : {
                        ...fam,
                        active_revision: nextActiveRevision,
                        revisions: fam.revisions.map((rev) => ({
                          ...rev,
                          selected: rev.revision === nextActiveRevision,
                        })),
                      },
                ),
              );
            }}
          />
        );
        break;
      case "realtime":
        routeInspector = (
          <RealtimeCaptionInspector
            workbench={workbench}
            bookmarks={realtimeBookmarks}
            onBookmarksLoaded={setRealtimeBookmarks}
            onBookmarkCreated={(item) => setRealtimeBookmarks((prev) => [item, ...prev])}
            onPreviewCaption={setCaptionFinalized}
          />
        );
        break;
      case "meetings":
        routeInspector = (
          <MeetingAssistantInspector
            structured={structuredMinutes}
            onJumpChapter={(chapter) =>
              handleAuditionTrack(
                `章节 ${chapter.index + 1}：${chapter.title}`,
                structuredMinutes ? `会议 ${structuredMinutes.meeting_id}` : "归档会议",
                Math.max(1000, chapter.end_ms - chapter.start_ms),
              )
            }
          />
        );
        break;
      case "assistant":
        routeInspector = (
          <IntranetAssistantInspector
            projectId={assistantProjectId}
            onProjectIdChange={setAssistantProjectId}
            voiceId={assistantVoiceId}
            onVoiceIdChange={setAssistantVoiceId}
            voiceRevision={assistantVoiceRevision}
            onVoiceRevisionChange={setAssistantVoiceRevision}
            scopes={assistantScopes}
            onToggleScope={(scope) =>
              setAssistantScopes((prev) =>
                prev.includes(scope) ? prev.filter((item) => item !== scope) : [...prev, scope],
              )
            }
          />
        );
        break;
    }

    return (
      <>
        {routeInspector}
        <DeletionPreflightDrawer
          open={deletionDrawerVisible}
          title="安全删除预检与恢复"
          targetSummary="版本/摘要固定预检 · 绝不追删跨模块独立副本与审计证据"
          onClose={() => {
            setOverviewDeletionOpen(false);
            setVoicesDeletionOpen(false);
          }}
        >
          {deletionEverOpened ? (
            <Suspense fallback={<p role="status">正在加载删除预检引擎…</p>}>
              <DeletionPreflightPanel active={deletionDrawerVisible} />
            </Suspense>
          ) : null}
        </DeletionPreflightDrawer>
      </>
    );
  }

  return (
    <WorkstationShell
      tone="workbench"
      brandSubtitle="智能语音工作台"
      surfaces={surfaces}
      navItems={navItems}
      pageTitle={activeMeta.title}
      pageSubtitle={activeMeta.subtitle}
      inspectorTitle={activeMeta.inspectorTitle}
      inspector={renderInspector()}
      commands={commands}
      deploymentAlert={<ContractIdentityAlert />}
      boundaryLabel="当前部署共享 · 内网零外传"
      sidebarStatus={
        <SidebarStatusCard
          health={dockPlaying ? "ready" : "unknown"}
          primaryLabel={dockPlaying ? "试听播放中" : "内网语音就绪"}
          secondaryDetail="数据不出部署网络"
          badgeText="工作台"
        />
      }
      transportDock={
        <TransportDock
          track={dockTrack}
          currentTimeMs={dockTimeMs}
          playing={dockPlaying}
          playbackRate={dockRate}
          volume={dockVolume}
          onTogglePlay={() => setDockPlaying((prev) => !prev)}
          onSeek={setDockTimeMs}
          onRateChange={setDockRate}
          onVolumeChange={setDockVolume}
        />
      }
    >
      <p className="wb-empty-hint">
        切换会停止实时采集和播放并中止实时会话，其他已提交的语音任务继续运行。当前部署中的项目、音色与结果由所有工作台使用者共享。
      </p>

      {route === "overview" ? (
        <OverviewProjectsPage
          workbench={workbench}
          speechSource={speechSource}
          manuscriptsOpen={manuscriptsOpen}
          onOpenManuscripts={() => setManuscriptsOpen(true)}
          onNavigate={navigate}
          onAuditionTrack={handleAuditionTrack}
        />
      ) : null}

      {route === "asr" ? (
        <FileAsrPage
          workbench={workbench}
          onImportTranscript={(result) => {
            setSpeechSource({
              kind: "speech_artifact",
              artifact_id: result.transcript_artifact_id,
              receipt_id: result.receipt_id,
            });
            setManuscriptsOpen(true);
            navigate("overview");
          }}
          onAuditionTrack={handleAuditionTrack}
        />
      ) : null}

      <div hidden={route !== "tts"}>
        <DubbingStudioPage
          workbench={workbench}
          active={route === "tts"}
          mode={dubbingMode}
          onModeChange={setDubbingMode}
          speakingRate={dubbingRate}
          prosodyStability={dubbingStability}
          selectedVoiceId={dubbingVoiceId}
          onAuditionTrack={handleAuditionTrack}
        />
      </div>

      <div hidden={route !== "voice-design"}>
        {voiceDesignOpened ? (
          <VoiceDesignStudioPage
            active={route === "voice-design"}
            selectedCandidateId={designCandidateId}
            compareIds={designCompareIds}
            onSelectCandidate={setDesignCandidateId}
            onToggleCompare={(id) =>
              setDesignCompareIds((prev) =>
                prev.includes(id) ? prev.filter((item) => item !== id) : [...prev.slice(-1), id],
              )
            }
            onAuditionTrack={handleAuditionTrack}
          />
        ) : null}
      </div>

      {route === "voice-clone" ? (
        <VoiceCloneStudioPage
          acousticApi={resolvedAcousticApi}
          report={cloneReport}
          onReportChange={setCloneReport}
          onAuditionTrack={handleAuditionTrack}
        />
      ) : null}

      {route === "voices" ? (
        <SharedVoicesPage
          acousticApi={resolvedAcousticApi}
          families={voiceFamilies}
          selectedVoiceId={selectedFamilyId}
          onFamiliesLoaded={setVoiceFamilies}
          onSelectVoice={setSelectedFamilyId}
          onAuditionTrack={handleAuditionTrack}
        />
      ) : null}

      <div hidden={route !== "realtime"}>
        {realtimeOpened ? (
          <RealtimeCaptionPage
            finalizedLine={captionFinalized}
            partialLine={captionPartial}
            captionSize={captionSize}
            onCaptionSizeChange={setCaptionSize}
            captionPinned={captionPinned}
            onCaptionPinnedChange={setCaptionPinned}
            bookmarks={realtimeBookmarks}
            vuLevelDb={-42}
            vuActive={false}
          >
            <Suspense
              fallback={
                <p role="status" className="wb-lazy-fallback">
                  正在加载实时字幕工作台…
                </p>
              }
            >
              <RealtimeHost active={route === "realtime"} />
            </Suspense>
          </RealtimeCaptionPage>
        ) : null}
      </div>

      <div hidden={route !== "meetings"}>
        {meetingOpened ? (
          <MeetingAssistantPage
            workbench={workbench}
            structured={structuredMinutes}
            onStructuredLoaded={setStructuredMinutes}
            onAuditionTrack={handleAuditionTrack}
          >
            <Suspense
              fallback={
                <p role="status" className="wb-lazy-fallback">
                  正在加载会议助手工作台…
                </p>
              }
            >
              <MeetingHost active={route === "meetings"} />
            </Suspense>
          </MeetingAssistantPage>
        ) : null}
      </div>

      <div hidden={route !== "assistant"}>
        {assistantOpened ? (
          <IntranetAssistantPage
            workbench={workbench}
            projectId={assistantProjectId}
            voiceId={assistantVoiceId}
            voiceRevision={assistantVoiceRevision}
            scopes={assistantScopes}
            turns={groundedTurns}
            onTurnAdded={(turn) => setGroundedTurns((prev) => [turn, ...prev])}
            onTurnUpdated={(turn) =>
              setGroundedTurns((prev) =>
                prev.map((item) => (item.turn.id === turn.turn.id ? turn : item)),
              )
            }
            onHandoffToDubbing={() => {
              setDubbingMode("segments");
              navigate("tts");
            }}
          >
            <Suspense
              fallback={
                <p role="status" className="wb-lazy-fallback">
                  正在加载语音助手工作台…
                </p>
              }
            >
              <AssistantHost active={route === "assistant"} />
            </Suspense>
          </IntranetAssistantPage>
        ) : null}
      </div>
    </WorkstationShell>
  );
}
