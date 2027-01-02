import { lazy, Suspense, useState } from "react";
import {
  CandidateAuditionCard,
  type DesignCandidateItem,
} from "../components/CandidateAuditionCard";

const VoiceCreateHost = lazy(() => import("../voices/VoiceCreateHost"));

export interface VoiceDesignStudioPageProps {
  active: boolean;
  selectedCandidateId: string | null;
  compareIds: readonly string[];
  onSelectCandidate: (candidateId: string) => void;
  onToggleCompare: (candidateId: string) => void;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
}

const ACOUSTIC_TAGS = [
  "沉稳播音",
  "亲和客服",
  "清晰专题",
  "温暖叙述",
  "低语速",
  "高清晰度",
] as const;

const DESIGN_CANDIDATES: readonly DesignCandidateItem[] = [
  {
    candidateId: "cand-alpha",
    label: "候选 A · 沉稳播音",
    seed: 104729,
    tags: ["沉稳播音", "中低频饱满"],
    profile: { warmth: 0.84, brightness: 0.62, pace: 0.54 },
    peaks: [0.3, 0.56, 0.72, 0.64, 0.82, 0.7, 0.52, 0.44, 0.76, 0.68, 0.48, 0.36],
    durationMs: 8000,
    status: "contract",
  },
  {
    candidateId: "cand-beta",
    label: "候选 B · 清晰专题",
    seed: 228941,
    tags: ["清晰专题", "齿音克制"],
    profile: { warmth: 0.66, brightness: 0.86, pace: 0.64 },
    peaks: [0.24, 0.48, 0.84, 0.76, 0.58, 0.66, 0.88, 0.62, 0.5, 0.74, 0.6, 0.32],
    durationMs: 8000,
    status: "contract",
  },
  {
    candidateId: "cand-gamma",
    label: "候选 C · 亲和客服",
    seed: 391087,
    tags: ["亲和客服", "语调自然"],
    profile: { warmth: 0.9, brightness: 0.72, pace: 0.6 },
    peaks: [0.34, 0.52, 0.66, 0.78, 0.68, 0.54, 0.62, 0.8, 0.72, 0.46, 0.56, 0.4],
    durationMs: 8000,
    status: "contract",
  },
  {
    candidateId: "cand-delta",
    label: "候选 D · 纪要速报",
    seed: 512603,
    tags: ["高清晰度", "节奏明快"],
    profile: { warmth: 0.58, brightness: 0.82, pace: 0.78 },
    peaks: [0.42, 0.74, 0.68, 0.88, 0.52, 0.78, 0.64, 0.84, 0.58, 0.7, 0.62, 0.38],
    durationMs: 8000,
    status: "contract",
  },
];

const STEPS = [
  "1. 描述音色特征",
  "2. 四候选盲听比选",
  "3. 全新业务句 A/B 复验",
  "4. 发布不可变 v1",
] as const;

/**
 * Screen 12: Voice Design Studio (4-step guided flow, prompt editor & acoustic tags,
 * 2x2 4-candidate audition grid with 3D acoustic meters, and VoiceCreateHost lifecycle).
 */
export function VoiceDesignStudioPage({
  active,
  selectedCandidateId,
  compareIds,
  onSelectCandidate,
  onToggleCompare,
  onAuditionTrack,
}: VoiceDesignStudioPageProps) {
  const [prompt, setPrompt] = useState(
    "沉稳清晰的普通话企业播音风格，中低频温润、吐字克制、适合内网业务汇报与政策宣贯。",
  );
  const [activeTags, setActiveTags] = useState<readonly string[]>(["沉稳播音", "高清晰度"]);
  const [playingId, setPlayingId] = useState<string | null>(null);
  const [timeMs, setTimeMs] = useState(0);

  function toggleTag(tag: string) {
    setActiveTags((prev) =>
      prev.includes(tag) ? prev.filter((item) => item !== tag) : [...prev, tag],
    );
  }

  const currentStepIndex = selectedCandidateId ? (compareIds.length >= 2 ? 2 : 1) : 0;

  return (
    <div className="wb-page-stack">
      <section className="wb-panel" aria-label="音色设计四步引导">
        <ol className="wb-step-strip">
          {STEPS.map((step, idx) => (
            <li
              key={step}
              className="wb-step-item"
              data-active={idx === currentStepIndex ? "true" : "false"}
            >
              {step}
            </li>
          ))}
        </ol>

        <div className="wb-form-stack">
          <label className="wb-field-label">
            自然语言音色特征描述
            <textarea
              rows={2}
              className="wb-field-textarea"
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
            />
          </label>
          <div className="wb-chip-row" role="group" aria-label="声学特征标签芯片">
            {ACOUSTIC_TAGS.map((tag) => (
              <button
                key={tag}
                type="button"
                className="wb-pill-btn"
                aria-pressed={activeTags.includes(tag)}
                onClick={() => toggleTag(tag)}
              >
                {tag}
              </button>
            ))}
          </div>
        </div>
      </section>

      <section className="wb-panel" aria-label="四候选三维特征听审网格">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">四候选听审与三维声学特征比选（2×2）</h2>
            <p className="wb-section-subtitle">
              基于确定性声学算子输出温暖度、明亮度与节奏感指标；选择基底候选并加入 A/B
              对比后在右侧完成泛化复验。
            </p>
          </div>
          <span className="wb-mono-meta">已加入 A/B：{compareIds.length} / 2</span>
        </div>

        <div className="wb-grid-2">
          {DESIGN_CANDIDATES.map((candidate) => (
            <CandidateAuditionCard
              key={candidate.candidateId}
              candidate={candidate}
              selected={selectedCandidateId === candidate.candidateId}
              inCompare={compareIds.includes(candidate.candidateId)}
              playing={playingId === candidate.candidateId}
              currentTimeMs={playingId === candidate.candidateId ? timeMs : 0}
              onSelect={onSelectCandidate}
              onToggleCompare={onToggleCompare}
              onSeek={(id, ms) => {
                setPlayingId(id);
                setTimeMs(ms);
              }}
              onTogglePlay={(id) => {
                const next = playingId === id ? null : id;
                setPlayingId(next);
                onAuditionTrack?.(candidate.label, `音色设计 seed #${candidate.seed}`, 8000);
              }}
            />
          ))}
        </div>
      </section>

      <Suspense
        fallback={
          <p role="status" className="wb-lazy-fallback">
            正在加载音色创作任务通道…
          </p>
        }
      >
        <VoiceCreateHost active={active} />
      </Suspense>
    </div>
  );
}

export interface VoiceDesignInspectorProps {
  selectedCandidateId: string | null;
  compareIds: readonly string[];
  onPublishCandidate?: (candidateId: string, verificationSentence: string) => void;
}

export function VoiceDesignInspector({
  selectedCandidateId,
  compareIds,
  onPublishCandidate,
}: VoiceDesignInspectorProps) {
  const [verificationSentence, setVerificationSentence] = useState(
    "请核对第二季度内网语音网关延迟报告，并于周五前归档发音词典修订。",
  );
  const [blindCheckPassed, setBlindCheckPassed] = useState(false);
  const [publishedNotice, setPublishedNotice] = useState<string | null>(null);

  const canPublish =
    selectedCandidateId !== null && verificationSentence.trim().length >= 8 && blindCheckPassed;

  function handlePublish() {
    // Second-layer application guard: refuses publish even if DOM disabled attribute is stripped.
    if (!canPublish || selectedCandidateId === null) return;
    onPublishCandidate?.(selectedCandidateId, verificationSentence.trim());
    setPublishedNotice(
      `已按候选 ${selectedCandidateId} 发起不可变 v1 发布校验（复验句长度 ${verificationSentence.trim().length} 字）。`,
    );
  }

  return (
    <>
      <section className="wb-inspector-section" aria-label="全新业务句 A/B 盲测复验">
        <h3 className="wb-inspector-heading">A/B 泛化复验与发布门禁</h3>
        <p className="wb-empty-hint">
          当前基底：{selectedCandidateId ?? "未选择"} · A/B 对比候选：
          {compareIds.length > 0 ? compareIds.join(" vs ") : "未加入"}
        </p>
        <label className="wb-field-label">
          全新业务复验句（至少 8 字）
          <textarea
            rows={2}
            className="wb-field-textarea"
            value={verificationSentence}
            onChange={(event) => setVerificationSentence(event.target.value)}
          />
        </label>
        <label className="wb-checkbox-row">
          <input
            type="checkbox"
            checked={blindCheckPassed}
            onChange={(event) => setBlindCheckPassed(event.target.checked)}
          />
          <span>已完成全新业务句 A/B 听审复验，确认自然度与多音字读音达标</span>
        </label>
        <button
          type="button"
          className="wb-voice-btn"
          disabled={!canPublish}
          onClick={handlePublish}
        >
          验证并发布不可变 v1
        </button>
        {publishedNotice ? (
          <p role="status" className="wb-status-box">
            {publishedNotice}
          </p>
        ) : null}
      </section>
    </>
  );
}
