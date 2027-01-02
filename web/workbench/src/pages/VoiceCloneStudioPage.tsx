import { useCallback, useState } from "react";
import { LiveVUMeter14, WaveformScrubber } from "@speechnexus/shared";
import {
  AcousticVoiceError,
  type AcousticPreflightReport,
  type AcousticVoiceApi,
} from "../api/workbench-studio-client";

export interface VoiceCloneStudioPageProps {
  acousticApi: AcousticVoiceApi;
  report: AcousticPreflightReport | null;
  onReportChange: (next: AcousticPreflightReport | null) => void;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
}

const PROMPTS = [
  {
    id: "p1",
    title: "场景一 · 四声调覆盖",
    text: "风声雨声读书声，声声入耳；系统升级与集群治理稳步推进。",
  },
  {
    id: "p2",
    title: "场景二 · 业务播报",
    text: "本次内网语音网关已完成显存预算校核，所有音频数据不出部署网络。",
  },
  {
    id: "p3",
    title: "场景三 · 多音字校对",
    text: "银行清算业务与行业规范并行落地，请按修订后的发音词典复核。",
  },
  {
    id: "p4",
    title: "场景四 · 会议纪要",
    text: "请各位负责人在周四下午三点前确认待办清单与验收里程碑。",
  },
  {
    id: "p5",
    title: "场景五 · 客服应答",
    text: "您好，已为您定位到当前任务编号，正在核验历史修订与释放回执。",
  },
] as const;

const CLONE_PEAKS_68 = Array.from({ length: 68 }, (_, idx) => {
  if (idx < 4 || idx > 62) return 0.1;
  const val = Math.abs(Math.sin(idx * 0.41) * 0.6 + Math.cos(idx * 0.17) * 0.28);
  return Number(Math.max(0.14, Math.min(0.92, val)).toFixed(2));
});

const IDLE_VU = {
  levels: [0.1, 0.12, 0.16, 0.14, 0.18, 0.12, 0.1, 0.08, 0.06, 0.06, 0.06, 0.06, 0.06, 0.06],
  peakDbtp: null,
  snrDb: null,
  clipped: false,
} as const;

/**
 * Screen 13: Voice Clone Studio (Guided Reading / Upload toggle, 5-scenario 4-tone
 * prompt cards, single-line whitespace-nowrap live pickup bar with LiveVUMeter14,
 * 68-bar WaveformScrubber with amber silence trim range, and 4-cell Acoustic Health Preflight).
 */
export function VoiceCloneStudioPage({
  acousticApi,
  report,
  onReportChange,
  onAuditionTrack,
}: VoiceCloneStudioPageProps) {
  const [inputMode, setInputMode] = useState<"guided" | "upload">("guided");
  const [activePromptId, setActivePromptId] = useState<string>("p1");
  const [assetId, setAssetId] = useState("asset-dry-voice-01");
  const [trimStartMs, setTrimStartMs] = useState(800);
  const [trimEndMs, setTrimEndMs] = useState(14900);
  const [currentMs, setCurrentMs] = useState(800);
  const [playing, setPlaying] = useState(false);
  const [loading, setLoading] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [supplementalSamples, setSupplementalSamples] = useState<readonly string[]>([
    "主干声样本 #1（15s 朗读）",
  ]);

  const activePrompt = PROMPTS.find((item) => item.id === activePromptId) ?? PROMPTS[0];

  const handleRunPreflight = useCallback(async () => {
    setLoading(true);
    setErrorText(null);
    try {
      const next = await acousticApi.runAcousticPreflight(assetId.trim(), {
        min_snr_db: 25,
        max_peak_dbtp: -1.0,
        max_rt60_s: 0.4,
        min_speech_ratio: 0.75,
      });
      onReportChange(next);
      setTrimStartMs(next.suggested_trim_ms.start_ms);
      setTrimEndMs(next.suggested_trim_ms.end_ms);
    } catch (error) {
      setErrorText(
        error instanceof AcousticVoiceError
          ? `声学健康预检失败（${error.code}）`
          : "当前部署暂未返回声学健康预检结果，请确认音频资产已上传并重试。",
      );
    } finally {
      setLoading(false);
    }
  }, [acousticApi, assetId, onReportChange]);

  const durationMs = report?.duration_ms ?? 16000;
  const peaks = report && report.waveform_peaks.length > 0 ? report.waveform_peaks : CLONE_PEAKS_68;

  return (
    <div className="wb-page-stack">
      <div className="wb-action-bar">
        <div className="wb-action-group" role="group" aria-label="样本采集方式">
          <button
            type="button"
            className="wb-pill-btn"
            aria-pressed={inputMode === "guided"}
            onClick={() => setInputMode("guided")}
          >
            引导朗读
          </button>
          <button
            type="button"
            className="wb-pill-btn"
            aria-pressed={inputMode === "upload"}
            onClick={() => setInputMode("upload")}
          >
            上传干声
          </button>
        </div>
        <div className="wb-action-group">
          <label className="wb-field-label">
            干声资产 ID
            <input
              type="text"
              className="wb-field-input"
              value={assetId}
              onChange={(event) => setAssetId(event.target.value)}
            />
          </label>
          <button
            type="button"
            className="wb-voice-btn"
            disabled={loading || assetId.trim().length < 3}
            onClick={() => void handleRunPreflight()}
          >
            {loading ? "执行声学预检中…" : "执行声学健康预检"}
          </button>
        </div>
      </div>

      {errorText ? (
        <p role="alert" className="wb-alert-box">
          {errorText}
        </p>
      ) : null}

      {inputMode === "guided" ? (
        <section className="wb-panel" aria-label="五场景四声调朗读提词卡">
          <div className="wb-panel-header">
            <h2 className="wb-section-title">5 场景四声调引导朗读提词卡</h2>
            <div className="wb-chip-row">
              {PROMPTS.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="wb-pill-btn"
                  aria-pressed={activePromptId === item.id}
                  onClick={() => setActivePromptId(item.id)}
                >
                  {item.title}
                </button>
              ))}
            </div>
          </div>
          <p className="wb-status-box">{activePrompt.text}</p>
        </section>
      ) : (
        <section className="wb-panel" aria-label="上传干声参数要求">
          <h2 className="wb-section-title">企业内网干声上传规范</h2>
          <p className="wb-section-subtitle">
            建议上传 10–30 秒无背景音乐的单声道 WAV/FLAC（≥ 24
            kHz），上传后点击「执行声学健康预检」核验 SNR、真峰值、RT60 与人声占比。
          </p>
        </section>
      )}

      <div className="wb-pickup-bar" role="group" tabIndex={0} aria-label="单行紧凑实时拾音状态栏">
        <span className="wb-pickup-status">
          拾音通道：待显式授权 · 采样率 {report?.sample_rate_hz ?? 24000} Hz · 建议裁剪{" "}
          {(trimStartMs / 1000).toFixed(1)}s — {(trimEndMs / 1000).toFixed(1)}s
        </span>
        <LiveVUMeter14
          label="克隆干声拾音电平"
          active={false}
          initialFrame={
            report
              ? {
                  levels: IDLE_VU.levels,
                  peakDbtp: report.metrics.peak_dbtp,
                  snrDb: report.metrics.snr_db,
                  clipped: report.metrics.clipping_detected,
                }
              : IDLE_VU
          }
        />
      </div>

      <section className="wb-panel" aria-label="静音裁剪声波与四宫格声学健康预检">
        <div className="wb-panel-header">
          <div>
            <h3 className="wb-section-title">68 柱干声波形与首尾静音裁剪边界</h3>
            <p className="wb-section-subtitle">
              琥珀裁剪边界仅作非破坏性起止定位；可在下方微调起止毫秒数。
            </p>
          </div>
          <div className="wb-action-group">
            <label className="wb-field-label">
              起点 (ms)
              <input
                type="number"
                className="wb-field-input"
                min={0}
                max={Math.max(0, trimEndMs - 500)}
                value={trimStartMs}
                onChange={(event) => setTrimStartMs(Number(event.target.value))}
              />
            </label>
            <label className="wb-field-label">
              终点 (ms)
              <input
                type="number"
                className="wb-field-input"
                min={trimStartMs + 500}
                max={durationMs}
                value={trimEndMs}
                onChange={(event) => setTrimEndMs(Number(event.target.value))}
              />
            </label>
          </div>
        </div>

        <WaveformScrubber
          label="68 柱克隆参考干声波形"
          peaks={peaks}
          durationMs={durationMs}
          currentTimeMs={currentMs}
          playing={playing}
          trimRangeMs={[trimStartMs, trimEndMs]}
          accent="voice"
          onSeek={setCurrentMs}
          onTogglePlay={() => {
            setPlaying((prev) => !prev);
            onAuditionTrack?.("音色克隆参考干声", assetId, durationMs);
          }}
        />

        <div className="wb-grid-4" role="group" aria-label="四宫格声学健康预检指标">
          <article className="wb-health-card">
            <div className="wb-work-head">
              <span className="wb-card-title">信噪比 SNR</span>
              <span
                className="wb-tag-pill"
                data-tone={report ? (report.checks.snr_passed ? "pass" : "reject") : undefined}
              >
                {report ? (report.checks.snr_passed ? "达标" : "偏低") : "待检测"}
              </span>
            </div>
            <strong className="wb-mono-meta">
              {report ? `${report.metrics.snr_db.toFixed(1)} dB` : "— dB"}
            </strong>
            <span className="wb-empty-hint">要求 ≥ 25.0 dB</span>
          </article>

          <article className="wb-health-card">
            <div className="wb-work-head">
              <span className="wb-card-title">真峰值 dBTP</span>
              <span
                className="wb-tag-pill"
                data-tone={report ? (report.checks.peak_passed ? "pass" : "reject") : undefined}
              >
                {report ? (report.checks.peak_passed ? "防削波" : "削波风险") : "待检测"}
              </span>
            </div>
            <strong className="wb-mono-meta">
              {report ? `${report.metrics.peak_dbtp.toFixed(1)} dBTP` : "— dBTP"}
            </strong>
            <span className="wb-empty-hint">要求 ≤ -1.0 dBTP</span>
          </article>

          <article className="wb-health-card">
            <div className="wb-work-head">
              <span className="wb-card-title">混响 RT60</span>
              <span
                className="wb-tag-pill"
                data-tone={report ? (report.checks.rt60_passed ? "pass" : "warn") : undefined}
              >
                {report
                  ? report.metrics.rt60_status === "measured"
                    ? report.checks.rt60_passed
                      ? "干声优良"
                      : "混响偏高"
                    : "衰减尾不足"
                  : "待检测"}
              </span>
            </div>
            <strong className="wb-mono-meta">
              {report && report.metrics.rt60_s !== null
                ? `${report.metrics.rt60_s.toFixed(2)} s`
                : "— s"}
            </strong>
            <span className="wb-empty-hint">要求 ≤ 0.40 s</span>
          </article>

          <article className="wb-health-card">
            <div className="wb-work-head">
              <span className="wb-card-title">有效人声占比</span>
              <span
                className="wb-tag-pill"
                data-tone={
                  report ? (report.checks.speech_ratio_passed ? "pass" : "warn") : undefined
                }
              >
                {report ? (report.checks.speech_ratio_passed ? "充足" : "静音过多") : "待检测"}
              </span>
            </div>
            <strong className="wb-mono-meta">
              {report ? `${Math.round(report.metrics.speech_ratio * 100)}%` : "— %"}
            </strong>
            <span className="wb-empty-hint">要求 ≥ 75%</span>
          </article>
        </div>

        <div className="wb-action-bar">
          <div className="wb-chip-row">
            {supplementalSamples.map((sample) => (
              <span key={sample} className="wb-chip">
                {sample}
              </span>
            ))}
          </div>
          <button
            type="button"
            className="wb-secondary-btn"
            disabled={supplementalSamples.length >= 4}
            onClick={() =>
              setSupplementalSamples((prev) => [...prev, `补录样本 #${prev.length + 1}（待预检）`])
            }
          >
            添加补录样本槽位 ({supplementalSamples.length}/4)
          </button>
        </div>
      </section>
    </div>
  );
}

export interface VoiceCloneInspectorProps {
  report: AcousticPreflightReport | null;
  onSubmitClone?: (payload: {
    assetId: string;
    verbatimText: string;
    consentAttested: boolean;
  }) => void;
}

export function VoiceCloneInspector({ report, onSubmitClone }: VoiceCloneInspectorProps) {
  const [verbatimText, setVerbatimText] = useState(
    "本次内网语音网关已完成显存预算校核，所有音频数据不出部署网络。",
  );
  const [consentChecked, setConsentChecked] = useState(false);
  const [submittedNotice, setSubmittedNotice] = useState<string | null>(null);

  const preflightPassed =
    report !== null && report.overall_status !== "reject" && !report.metrics.clipping_detected;
  const canSubmitClone = preflightPassed && consentChecked && verbatimText.trim().length >= 6;

  function handleSubmitClone() {
    // Second-layer application guard: blocks submission even when DOM disabled attribute is removed.
    if (!canSubmitClone || report === null) return;
    onSubmitClone?.({
      assetId: report.asset_id,
      verbatimText: verbatimText.trim(),
      consentAttested: true,
    });
    setSubmittedNotice(
      `已确认声学预检（${report.overall_status}）与本人授权，提交音色克隆任务（资产 ${report.asset_id}）。`,
    );
  }

  return (
    <section className="wb-inspector-section" aria-label="逐字对齐复验与本人授权确认">
      <h3 className="wb-inspector-heading">逐字对齐复验与本人授权门禁</h3>
      <p className="wb-empty-hint">
        预检状态：
        {report
          ? `${report.overall_status}（SNR ${report.metrics.snr_db.toFixed(1)} dB · 真峰值 ${report.metrics.peak_dbtp.toFixed(1)} dBTP）`
          : "尚未执行声学健康预检（未通过前禁止提交克隆）"}
      </p>
      <label className="wb-field-label">
        干声逐字参考文本
        <textarea
          rows={2}
          className="wb-field-textarea"
          value={verbatimText}
          onChange={(event) => setVerbatimText(event.target.value)}
        />
      </label>
      <label className="wb-checkbox-row">
        <input
          type="checkbox"
          checked={consentChecked}
          onChange={(event) => setConsentChecked(event.target.checked)}
        />
        <span>本人确认该干声已获说话人明确授权，仅用于当前企业内网受控部署的合规播报场景</span>
      </label>
      <button
        type="button"
        className="wb-voice-btn"
        disabled={!canSubmitClone}
        onClick={handleSubmitClone}
      >
        确认授权并提交克隆
      </button>
      {submittedNotice ? (
        <p role="status" className="wb-status-box">
          {submittedNotice}
        </p>
      ) : null}
    </section>
  );
}
