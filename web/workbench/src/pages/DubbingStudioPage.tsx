import { lazy, Suspense, useCallback, useState } from "react";
import { VoicePersonaAvatar, WaveformScrubber } from "@speechnexus/shared";
import { FileTaskHost } from "../file-workflow/FileTaskHost";
import {
  WorkbenchResponseError,
  type Contracts,
  type WorkbenchClient,
} from "../manuscripts/workbench-client";

const RealtimeTtsHost = lazy(() => import("../realtime/RealtimeTtsHost"));
const DubbingUnitsVerifyHost = lazy(() => import("../dubbing/DubbingUnitsVerifyHost"));

export type DubbingStudioMode = "segments" | "single-tts" | "realtime-tts" | "units-verify";

export interface DubbingStudioPageProps {
  workbench: WorkbenchClient;
  active: boolean;
  mode: DubbingStudioMode;
  onModeChange: (next: DubbingStudioMode) => void;
  speakingRate: number;
  prosodyStability: number;
  selectedVoiceId: string;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
}

const SEG_WAVE_PEAKS = [
  0.2, 0.45, 0.62, 0.78, 0.54, 0.4, 0.72, 0.86, 0.64, 0.48, 0.58, 0.7, 0.36, 0.5, 0.42, 0.28,
] as const;

interface LocalSegmentDraft {
  readonly id: string;
  readonly ordinal: number;
  readonly revision: string;
  readonly text: string;
  readonly voiceId: string;
  readonly phonemeLabel: string;
  readonly pauseAfterMs: number;
  readonly emphasisText: string;
  readonly takeCount: number;
  readonly status: string;
}

const DEFAULT_LOCAL_SEGMENTS: readonly LocalSegmentDraft[] = [
  {
    id: "seg-local-1",
    ordinal: 0,
    revision: "1",
    text: "欢迎收听声枢企业内网语音平台季度播报。",
    voiceId: "voice-anchor-01",
    phonemeLabel: "声枢 shēng shū",
    pauseAfterMs: 400,
    emphasisText: "声枢",
    takeCount: 1,
    status: "ready",
  },
  {
    id: "seg-local-2",
    ordinal: 1,
    revision: "1",
    text: "全量音频处理与音色资产均封闭运行于内网受控环境。",
    voiceId: "voice-anchor-01",
    phonemeLabel: "资产 zī chǎn",
    pauseAfterMs: 300,
    emphasisText: "内网受控环境",
    takeCount: 1,
    status: "ready",
  },
  {
    id: "seg-local-3",
    ordinal: 2,
    revision: "1",
    text: "如需进一步精修语速与停顿，可在右侧调整韵律稳定度并导出成品与 SRT 字幕。",
    voiceId: "voice-broadcast-02",
    phonemeLabel: "停顿 tíng dùn",
    pauseAfterMs: 250,
    emphasisText: "SRT 字幕",
    takeCount: 0,
    status: "pending",
  },
];

/**
 * Screen 11: Dubbing Studio (Two-Layer Segment Block Editor + History Takes +
 * Single-Task TTS + Streaming Realtime TTS + Render-Unit/Export Reconciliation).
 */
export function DubbingStudioPage({
  workbench,
  active,
  mode,
  onModeChange,
  speakingRate,
  prosodyStability,
  selectedVoiceId,
  onAuditionTrack,
}: DubbingStudioPageProps) {
  const [projectId, setProjectId] = useState("project-demo-01");
  const [scriptTitle, setScriptTitle] = useState("季度播报分段配音稿");
  const [scripts, setScripts] = useState<readonly Contracts["DubbingScript"][]>([]);
  const [activeScript, setActiveScript] = useState<Contracts["DubbingScriptDetail"] | null>(null);
  const [localSegments, setLocalSegments] =
    useState<readonly LocalSegmentDraft[]>(DEFAULT_LOCAL_SEGMENTS);
  const [playingSegId, setPlayingSegId] = useState<string | null>(null);
  const [segTimeMs, setSegTimeMs] = useState(0);
  const [srtOutput, setSrtOutput] = useState<string | null>(null);
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [statusNote, setStatusNote] = useState<string | null>(null);
  const [errorNote, setErrorNote] = useState<string | null>(null);
  const [realtimeTtsOpened, setRealtimeTtsOpened] = useState(false);
  const [unitsOpened, setUnitsOpened] = useState(false);

  const handleLoadScripts = useCallback(async () => {
    setBusyAction("list");
    setErrorNote(null);
    setStatusNote(null);
    try {
      const list = await workbench.dubbingScripts(projectId.trim());
      setScripts(list.data);
      setStatusNote(`已读取项目 ${projectId.trim()} 下 ${list.data.length} 份配音脚本。`);
    } catch (error) {
      setErrorNote(
        error instanceof WorkbenchResponseError
          ? `读取配音脚本失败（${error.code}）`
          : "当前部署暂未连接工作台分段配音读源。",
      );
    } finally {
      setBusyAction(null);
    }
  }, [projectId, workbench]);

  const handleCreateScript = useCallback(async () => {
    setBusyAction("create");
    setErrorNote(null);
    setStatusNote(null);
    try {
      const key = `dubbing-create-${Date.now()}`;
      const detail = await workbench.createDubbingScript(
        projectId.trim(),
        {
          title: scriptTitle.trim() || "企业分段配音稿",
          default_voice: { id: selectedVoiceId, revision: "1" },
          default_model: "tts-quality-v1",
          model_binding: { id: "binding-tts-01", revision: "1" },
          initial_segments: localSegments.map((seg) => ({
            text: seg.text,
            speaking_rate: speakingRate,
            prosody_stability: prosodyStability,
            pause_after_ms: seg.pauseAfterMs,
          })),
        },
        key,
      );
      setActiveScript(detail);
      setScripts((prev) => [detail.script, ...prev.filter((item) => item.id !== detail.script.id)]);
      setStatusNote(`已创建配音脚本「${detail.script.title}」（${detail.segments.length} 段）。`);
    } catch (error) {
      setErrorNote(
        error instanceof WorkbenchResponseError
          ? `创建配音脚本失败（${error.code}）`
          : "创建配音脚本失败，请确认项目 ID 与工作台服务状态。",
      );
    } finally {
      setBusyAction(null);
    }
  }, [
    localSegments,
    projectId,
    prosodyStability,
    scriptTitle,
    selectedVoiceId,
    speakingRate,
    workbench,
  ]);

  const handleRenderTake = useCallback(
    async (segmentId: string, revision: string) => {
      if (!activeScript) {
        setLocalSegments((prev) =>
          prev.map((item) =>
            item.id === segmentId
              ? { ...item, takeCount: item.takeCount + 1, status: "ready" }
              : item,
          ),
        );
        setStatusNote(`段落 ${segmentId} 已记录本地试听 Take；绑定项目脚本后将派发真实渲染任务。`);
        return;
      }
      setBusyAction(`take-${segmentId}`);
      setErrorNote(null);
      try {
        const take = await workbench.createDubbingSegmentTake(
          segmentId,
          { expected_revision: revision },
          `dubbing-take-${segmentId}-${Date.now()}`,
        );
        setStatusNote(
          `已提交段落 ${segmentId} 不可变 Take（${take.take_id}，状态：${take.status}）。`,
        );
      } catch (error) {
        setErrorNote(
          error instanceof WorkbenchResponseError
            ? `提交单段重渲染失败（${error.code}）`
            : "提交单段重渲染失败。",
        );
      } finally {
        setBusyAction(null);
      }
    },
    [activeScript, workbench],
  );

  const handleExportSrt = useCallback(async () => {
    if (!activeScript) {
      const previewSrt = localSegments
        .map((seg, idx) => {
          const startSec = idx * 4;
          const endSec = startSec + 3;
          return `${idx + 1}\n00:00:0${startSec},000 --> 00:00:0${endSec},600\n${seg.text}`;
        })
        .join("\n\n");
      setSrtOutput(previewSrt);
      setStatusNote("已生成本地预览 SRT 字幕；绑定服务端配音脚本后将导出精确毫秒时码。");
      return;
    }
    setBusyAction("srt");
    setErrorNote(null);
    try {
      const doc = await workbench.exportDubbingScriptSrt(activeScript.script.id);
      setSrtOutput(doc.srt_text);
      setStatusNote(
        `已导出精确毫秒 SRT（共 ${doc.cues.length} 条字幕，总长 ${doc.total_duration_ms} ms）。`,
      );
    } catch (error) {
      setErrorNote(
        error instanceof WorkbenchResponseError
          ? `导出 SRT 失败（${error.code}）`
          : "导出 SRT 失败。",
      );
    } finally {
      setBusyAction(null);
    }
  }, [activeScript, localSegments, workbench]);

  const handleSelectMode = (next: DubbingStudioMode) => {
    if (next === "realtime-tts") setRealtimeTtsOpened(true);
    if (next === "units-verify") setUnitsOpened(true);
    onModeChange(next);
  };

  const displaySegments = activeScript
    ? activeScript.segments.map((seg) => ({
        id: seg.id,
        ordinal: seg.ordinal,
        revision: seg.revision,
        text: seg.text,
        voiceId: seg.voice.id,
        phonemeLabel:
          seg.phoneme_overrides.map((p) => `${p.span} ${p.pinyin}`).join(" · ") || "默认读音",
        pauseAfterMs: seg.pause_after_ms,
        emphasisText:
          seg.emphasis_spans.length > 0 ? `重音 ${seg.emphasis_spans.length} 处` : "自然重音",
        takeCount: seg.take_count,
        status: seg.status,
      }))
    : localSegments;

  return (
    <div className="wb-page-stack">
      <div className="wb-mode-tabs" role="tablist" aria-label="配音台工作模式">
        <button
          type="button"
          role="tab"
          className="wb-mode-tab"
          aria-selected={mode === "segments"}
          onClick={() => handleSelectMode("segments")}
        >
          分段精修工坊
        </button>
        <button
          type="button"
          role="tab"
          className="wb-mode-tab"
          aria-selected={mode === "single-tts"}
          onClick={() => handleSelectMode("single-tts")}
        >
          文本配音
        </button>
        <button
          type="button"
          role="tab"
          className="wb-mode-tab"
          aria-selected={mode === "realtime-tts"}
          onClick={() => handleSelectMode("realtime-tts")}
        >
          实时配音
        </button>
        <button
          type="button"
          role="tab"
          className="wb-mode-tab"
          aria-selected={mode === "units-verify"}
          onClick={() => handleSelectMode("units-verify")}
        >
          渲染单元与导出对账
        </button>
      </div>

      {mode === "segments" ? (
        <div className="wb-page-stack">
          <div className="wb-action-bar">
            <div className="wb-action-group">
              <label className="wb-field-label">
                项目 ID
                <input
                  type="text"
                  className="wb-field-input"
                  value={projectId}
                  onChange={(event) => setProjectId(event.target.value)}
                />
              </label>
              <label className="wb-field-label">
                脚本标题
                <input
                  type="text"
                  className="wb-field-input"
                  value={scriptTitle}
                  onChange={(event) => setScriptTitle(event.target.value)}
                />
              </label>
            </div>
            <div className="wb-action-group">
              <button
                type="button"
                className="wb-secondary-btn"
                disabled={busyAction !== null}
                onClick={() => void handleLoadScripts()}
              >
                {busyAction === "list" ? "读取中…" : "读取历史配音作品"}
              </button>
              <button
                type="button"
                className="wb-voice-btn"
                disabled={busyAction !== null}
                onClick={() => void handleCreateScript()}
              >
                {busyAction === "create" ? "创建中…" : "保存为分段配音脚本"}
              </button>
              <button
                type="button"
                className="wb-secondary-btn"
                disabled={busyAction !== null}
                onClick={() => void handleExportSrt()}
              >
                导出精确 SRT
              </button>
            </div>
          </div>

          {statusNote ? (
            <p role="status" className="wb-status-box">
              {statusNote}
            </p>
          ) : null}
          {errorNote ? (
            <p role="alert" className="wb-alert-box">
              {errorNote}
            </p>
          ) : null}

          {scripts.length > 0 ? (
            <section className="wb-panel" aria-label="历史配音作品列表">
              <h3 className="wb-section-title">历史配音作品（{scripts.length}）</h3>
              <div className="wb-chip-row">
                {scripts.map((script) => (
                  <button
                    key={script.id}
                    type="button"
                    className="wb-pill-btn"
                    aria-pressed={activeScript?.script.id === script.id}
                    onClick={() => {
                      void workbench
                        .dubbingScript(script.id)
                        .then(setActiveScript)
                        .catch(() => {
                          setErrorNote("读取所选脚本详情失败。");
                        });
                    }}
                  >
                    {script.title}（{script.segment_count} 段 · r{script.revision}）
                  </button>
                ))}
              </div>
            </section>
          ) : null}

          <section className="wb-panel" aria-label="段落积木式配音卡流">
            <div className="wb-panel-header">
              <div>
                <h2 className="wb-section-title">
                  段落积木式配音卡（支持多音字、停顿与单段 Take）
                </h2>
                <p className="wb-section-subtitle">
                  当前参数：音色 {selectedVoiceId} · 语速 {speakingRate.toFixed(2)}x · 韵律稳定度{" "}
                  {Math.round(prosodyStability * 100)}%
                </p>
              </div>
            </div>

            {displaySegments.map((seg) => {
              const isPlaying = playingSegId === seg.id;
              return (
                <article key={seg.id} className="wb-segment-card">
                  <div className="wb-segment-head">
                    <div className="wb-voice-identity">
                      <VoicePersonaAvatar voiceId={seg.voiceId} size={30} decorative />
                      <strong>段落 #{seg.ordinal + 1}</strong>
                      <span className="wb-chip">多音字：{seg.phonemeLabel}</span>
                      <span className="wb-chip">段后停顿 {seg.pauseAfterMs} ms</span>
                      <span className="wb-chip">{seg.emphasisText}</span>
                    </div>
                    <div className="wb-action-group">
                      <span className="wb-mono-meta">
                        Take {seg.takeCount} · r{seg.revision}
                      </span>
                      <button
                        type="button"
                        className="wb-voice-btn"
                        disabled={busyAction === `take-${seg.id}`}
                        onClick={() => void handleRenderTake(seg.id, seg.revision)}
                      >
                        {busyAction === `take-${seg.id}` ? "渲染中…" : "单段重渲染 Take"}
                      </button>
                    </div>
                  </div>
                  <p className="wb-section-subtitle">{seg.text}</p>
                  <WaveformScrubber
                    label={`段落 ${seg.ordinal + 1} 试听声波`}
                    peaks={SEG_WAVE_PEAKS}
                    durationMs={6000}
                    currentTimeMs={isPlaying ? segTimeMs : 0}
                    playing={isPlaying}
                    accent="voice"
                    onSeek={(ms) => {
                      setPlayingSegId(seg.id);
                      setSegTimeMs(ms);
                    }}
                    onTogglePlay={() => {
                      setPlayingSegId(isPlaying ? null : seg.id);
                      onAuditionTrack?.(
                        `段落 #${seg.ordinal + 1}`,
                        `配音台 · ${seg.voiceId}`,
                        6000,
                      );
                    }}
                  />
                </article>
              );
            })}
          </section>

          {srtOutput ? (
            <section className="wb-panel" aria-label="导出 SRT 预览">
              <h3 className="wb-section-title">SRT 毫秒字幕输出预览</h3>
              <pre className="wb-mono-meta">{srtOutput}</pre>
            </section>
          ) : null}
        </div>
      ) : null}

      <div hidden={mode !== "single-tts"}>
        {active && mode === "single-tts" ? <FileTaskHost kind="tts" workbench={workbench} /> : null}
      </div>

      <div hidden={mode !== "realtime-tts"}>
        {realtimeTtsOpened ? (
          <Suspense fallback={<p role="status">正在加载实时配音引擎…</p>}>
            <RealtimeTtsHost active={active && mode === "realtime-tts"} />
          </Suspense>
        ) : null}
      </div>

      <div hidden={mode !== "units-verify"}>
        {unitsOpened ? (
          <Suspense fallback={<p role="status">正在加载渲染单元与导出对账工作台…</p>}>
            <DubbingUnitsVerifyHost active={active && mode === "units-verify"} />
          </Suspense>
        ) : null}
      </div>
    </div>
  );
}

export interface DubbingStudioInspectorProps {
  selectedVoiceId: string;
  onVoiceChange: (voiceId: string) => void;
  speakingRate: number;
  onRateChange: (rate: number) => void;
  prosodyStability: number;
  onStabilityChange: (stability: number) => void;
  exportFormat: "wav" | "mp3" | "m4a";
  onFormatChange: (format: "wav" | "mp3" | "m4a") => void;
}

const VOICE_PRESETS = [
  { id: "voice-anchor-01", label: "稳重播音男声" },
  { id: "voice-broadcast-02", label: "清晰专题女声" },
  { id: "voice-briefing-03", label: "会议纪要标准声" },
] as const;

export function DubbingStudioInspector({
  selectedVoiceId,
  onVoiceChange,
  speakingRate,
  onRateChange,
  prosodyStability,
  onStabilityChange,
  exportFormat,
  onFormatChange,
}: DubbingStudioInspectorProps) {
  return (
    <>
      <section className="wb-inspector-section" aria-label="配音音色切换">
        <h3 className="wb-inspector-heading">快速音色切换</h3>
        <div className="wb-form-stack">
          {VOICE_PRESETS.map((preset) => (
            <button
              key={preset.id}
              type="button"
              className="wb-pill-btn"
              aria-pressed={selectedVoiceId === preset.id}
              onClick={() => onVoiceChange(preset.id)}
            >
              {preset.label}（{preset.id}）
            </button>
          ))}
        </div>
      </section>

      <section className="wb-inspector-section" aria-label="语速与韵律稳定度控制">
        <h3 className="wb-inspector-heading">语速与韵律控制</h3>
        <label className="wb-field-label">
          语速：{speakingRate.toFixed(2)}x
          <input
            type="range"
            min={0.5}
            max={2.0}
            step={0.05}
            value={speakingRate}
            onChange={(event) => onRateChange(Number(event.target.value))}
          />
        </label>
        <label className="wb-field-label">
          韵律稳定度：{Math.round(prosodyStability * 100)}%
          <input
            type="range"
            min={0}
            max={1}
            step={0.05}
            value={prosodyStability}
            onChange={(event) => onStabilityChange(Number(event.target.value))}
          />
        </label>
      </section>

      <section className="wb-inspector-section" aria-label="成品音频与字幕导出格式">
        <h3 className="wb-inspector-heading">成品导出格式</h3>
        <div className="wb-action-group" role="group" aria-label="音频容器格式">
          {(["wav", "mp3", "m4a"] as const).map((fmt) => (
            <button
              key={fmt}
              type="button"
              className="wb-pill-btn"
              aria-pressed={exportFormat === fmt}
              onClick={() => onFormatChange(fmt)}
            >
              {fmt.toUpperCase()}
            </button>
          ))}
        </div>
        <p className="wb-empty-hint">
          当前导出目标：{exportFormat.toUpperCase()} + 精确毫秒 .SRT
          字幕，由工作台受控对象存储与导出桶锁 Worker 组装交付。
        </p>
      </section>
    </>
  );
}
