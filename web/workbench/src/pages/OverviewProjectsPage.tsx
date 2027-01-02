import { lazy, Suspense, useCallback, useState } from "react";
import { EnterpriseMetricCard, VoicePersonaAvatar, WaveformScrubber } from "@speechnexus/shared";
import {
  WorkbenchResponseError,
  type Contracts,
  type WorkbenchClient,
} from "../manuscripts/workbench-client";

const ManuscriptHost = lazy(() => import("../manuscripts/ManuscriptHost"));

export type WorkbenchQuickRoute = "asr" | "tts" | "voice-design" | "realtime";

export interface OverviewProjectsPageProps {
  workbench: WorkbenchClient;
  speechSource?:
    | Extract<Contracts["TranscriptCreateRequest"]["source"], { kind: "speech_artifact" }>
    | undefined;
  manuscriptsOpen: boolean;
  onOpenManuscripts: () => void;
  onNavigate: (route: WorkbenchQuickRoute) => void;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
}

const PREVIEW_PEAKS = [
  0.24, 0.42, 0.68, 0.56, 0.84, 0.72, 0.46, 0.34, 0.64, 0.88, 0.74, 0.52, 0.38, 0.62, 0.78, 0.44,
] as const;

const WORK_KIND_LABELS: Record<
  Contracts["WorkbenchOverview"]["recent_items"][number]["kind"],
  string
> = {
  transcript: "转写校对稿",
  dubbing_script: "分段配音作品",
  meeting: "归档会议纪要",
};

/**
 * Screen 09: Creation Overview & Project Works Library.
 * Zero business API requests on mount; reads GET /v1/workbench/overview only on explicit click.
 */
export function OverviewProjectsPage({
  workbench,
  speechSource,
  manuscriptsOpen,
  onOpenManuscripts,
  onNavigate,
  onAuditionTrack,
}: OverviewProjectsPageProps) {
  const [overview, setOverview] = useState<Contracts["WorkbenchOverview"] | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [auditionId, setAuditionId] = useState<string | null>(null);
  const [auditionMs, setAuditionMs] = useState(0);

  const loadOverview = useCallback(async () => {
    setLoading(true);
    setErrorText(null);
    try {
      const next = await workbench.overview();
      setOverview(next);
    } catch (error) {
      setErrorText(
        error instanceof WorkbenchResponseError
          ? `读取创作总览失败（${error.code}）`
          : "当前部署尚未连接工作台总览读源，请确认服务就绪后重试。",
      );
    } finally {
      setLoading(false);
    }
  }, [workbench]);

  const weeklyTotals =
    overview?.weekly_trend.map(
      (item) => item.transcripts_count + item.dubbing_segments_count + item.meetings_count,
    ) ?? [];
  const totalWorks = overview
    ? overview.counts.active_projects +
      overview.counts.transcripts +
      overview.counts.dubbing_scripts +
      overview.counts.sealed_meetings
    : null;

  return (
    <div className="wb-page-stack">
      <div className="wb-action-bar">
        <div>
          <h2 className="wb-section-title">创作总览与团队共享作品库</h2>
          <p className="wb-section-subtitle">
            首屏不自动拉取业务数据；点击右侧按钮按需加载最新作品卡片、近 7
            日创作趋势与常用共享音色。
          </p>
        </div>
        <div className="wb-action-group">
          <button
            type="button"
            className="wb-secondary-btn"
            aria-pressed={manuscriptsOpen}
            onClick={onOpenManuscripts}
          >
            项目与稿件
          </button>
          <button
            type="button"
            className="wb-primary-btn"
            disabled={loading}
            onClick={() => void loadOverview()}
          >
            {loading ? "读取创作总览中…" : "读取创作总览"}
          </button>
        </div>
      </div>

      {errorText ? (
        <p role="alert" className="wb-alert-box">
          {errorText}
        </p>
      ) : null}

      <section className="wb-quick-grid-4" aria-label="高频创作快捷入口">
        <button
          type="button"
          className="wb-quick-card"
          data-accent="structural"
          onClick={() => onNavigate("asr")}
        >
          <strong>录音转写与多轨校对</strong>
          <span className="wb-section-subtitle">上传音频并进入说话人 DAW 校对台</span>
        </button>
        <button
          type="button"
          className="wb-quick-card"
          data-accent="voice"
          onClick={() => onNavigate("tts")}
        >
          <strong>分段配音台</strong>
          <span className="wb-section-subtitle">多音字注音、停顿胶囊与单段 Take 精修</span>
        </button>
        <button
          type="button"
          className="wb-quick-card"
          data-accent="voice"
          onClick={() => onNavigate("voice-design")}
        >
          <strong>音色设计工坊</strong>
          <span className="wb-section-subtitle">自然语言生成四候选并做 A/B 盲测</span>
        </button>
        <button
          type="button"
          className="wb-quick-card"
          data-accent="structural"
          onClick={() => onNavigate("realtime")}
        >
          <strong>实时会议字幕</strong>
          <span className="wb-section-subtitle">低延迟实时流与会中重点速记</span>
        </button>
      </section>

      <section className="wb-kpi-grid-3" aria-label="近七日创作效率趋势">
        <EnterpriseMetricCard
          title="活跃项目与作品总量"
          value={totalWorks === null ? null : String(totalWorks)}
          emptyText="待读取"
          trendText={
            overview
              ? `项目 ${overview.counts.active_projects} · 转写 ${overview.counts.transcripts} · 配音 ${overview.counts.dubbing_scripts}`
              : "点击「读取创作总览」获取实测统计"
          }
          series={weeklyTotals}
          state={overview ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="分段配音作品"
          value={overview ? String(overview.counts.dubbing_scripts) : null}
          emptyText="待读取"
          trendText="两层扁平分段脚本与 SRT 同步导出"
          series={overview?.weekly_trend.map((item) => item.dubbing_segments_count) ?? []}
          state={overview ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="归档会议纪要"
          value={overview ? String(overview.counts.sealed_meetings) : null}
          emptyText="待读取"
          trendText={
            overview?.voice_catalogue_status === "ready"
              ? "共享音色目录与离线结构化纪要就绪"
              : "离线说话人统计与速记夹就绪"
          }
          series={overview?.weekly_trend.map((item) => item.meetings_count) ?? []}
          state={overview ? "ready" : "contract"}
        />
      </section>

      <section className="wb-panel" aria-label="最近活跃作品网格">
        <div className="wb-panel-header">
          <div>
            <h3 className="wb-section-title">最近活跃作品（紧凑 2×3 网格）</h3>
            <p className="wb-section-subtitle">
              展示转写校对稿、分段配音作品与归档会议纪要；自然内容流高度，无底部空白拉伸。
            </p>
          </div>
          <span className="wb-mono-meta">
            {overview ? `已载入 ${overview.recent_items.length} 项` : "未读取"}
          </span>
        </div>

        {overview && overview.recent_items.length > 0 ? (
          <div className="wb-grid-3">
            {overview.recent_items.slice(0, 6).map((work) => (
              <article key={`${work.kind}-${work.id}`} className="wb-work-card">
                <div className="wb-work-head">
                  <span className="wb-tag-pill">{WORK_KIND_LABELS[work.kind]}</span>
                  <span className="wb-mono-meta">{work.status}</span>
                </div>
                <h4 className="wb-card-title">{work.title}</h4>
                <span className="wb-mono-meta">
                  项目 {work.project_id} · 更新 {work.updated_at.slice(0, 16).replace("T", " ")}
                </span>
              </article>
            ))}
          </div>
        ) : (
          <p className="wb-empty-hint">
            {overview
              ? "当前部署暂无已创建的活跃作品，可在下方项目与稿件区创建或直接发起转写与配音。"
              : "点击顶部「读取创作总览」按需拉取当前部署的共享作品列表。"}
          </p>
        )}
      </section>

      <section className="wb-panel" aria-label="常用共享音色即时试听">
        <div className="wb-panel-header">
          <div>
            <h3 className="wb-section-title">常用团队共享音色快捷带</h3>
            <p className="wb-section-subtitle">经公开语音协议只读呈现，支持一键载入底部传输坞。</p>
          </div>
        </div>
        {overview && overview.featured_voices.length > 0 ? (
          <div className="wb-grid-2">
            {overview.featured_voices.slice(0, 4).map((voice) => {
              const isPlaying = auditionId === voice.voice_id;
              return (
                <article key={voice.voice_id} className="wb-voice-card">
                  <div className="wb-voice-head">
                    <div className="wb-voice-identity">
                      <VoicePersonaAvatar voiceId={voice.voice_id} size={34} decorative />
                      <div>
                        <h4 className="wb-card-title">{voice.display_name}</h4>
                        <span className="wb-mono-meta">
                          {voice.voice_id} · r{voice.revision}
                        </span>
                      </div>
                    </div>
                    <span className="wb-tag-pill">{voice.status}</span>
                  </div>
                  <WaveformScrubber
                    label={`${voice.display_name} 声波试听`}
                    peaks={PREVIEW_PEAKS}
                    durationMs={12000}
                    currentTimeMs={isPlaying ? auditionMs : 0}
                    playing={isPlaying}
                    accent="voice"
                    onSeek={(ms) => {
                      setAuditionId(voice.voice_id);
                      setAuditionMs(ms);
                    }}
                    onTogglePlay={() => {
                      setAuditionId(isPlaying ? null : voice.voice_id);
                      onAuditionTrack?.(voice.display_name, `共享音色 r${voice.revision}`, 12000);
                    }}
                  />
                </article>
              );
            })}
          </div>
        ) : (
          <p className="wb-empty-hint">读取创作总览后显示当前部署可用的共享音色快捷试听带。</p>
        )}
      </section>

      {manuscriptsOpen ? (
        <Suspense fallback={<p role="status">正在加载项目与稿件工作区…</p>}>
          <ManuscriptHost speechSource={speechSource} />
        </Suspense>
      ) : null}
    </div>
  );
}

export interface OverviewInspectorProps {
  drawerOpen: boolean;
  onToggleDrawer: () => void;
}

export function OverviewInspector({ drawerOpen, onToggleDrawer }: OverviewInspectorProps) {
  return (
    <>
      <section className="wb-inspector-section" aria-label="共享部署与版本边界">
        <h3 className="wb-inspector-heading">作品版本与共享部署说明</h3>
        <p className="wb-empty-hint">
          当前部署中的项目、稿件、分段配音脚本与音色对本部署所有使用者共享；每次修订均携带版本 CAS
          校验，避免并发覆盖。
        </p>
      </section>

      <section className="wb-inspector-section" aria-label="内容安全删除入口">
        <h3 className="wb-inspector-heading">安全删除预检与恢复</h3>
        <p className="wb-empty-hint">
          独立删除页已收敛至此抽屉：删除项目或稿件前必须先生成版本与摘要固定的预检计划并确认影响范围。
        </p>
        <button
          type="button"
          className="wb-secondary-btn"
          aria-expanded={drawerOpen}
          onClick={onToggleDrawer}
        >
          {drawerOpen ? "收起删除预检与恢复" : "删除预检与恢复"}
        </button>
      </section>
    </>
  );
}
