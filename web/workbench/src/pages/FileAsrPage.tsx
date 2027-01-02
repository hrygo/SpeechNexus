import { useMemo, useState } from "react";
import { Kbd, WaveformScrubber } from "@speechnexus/shared";
import { FileTaskHost } from "../file-workflow/FileTaskHost";
import type { WorkbenchClient } from "../manuscripts/workbench-client";
import {
  SpeakerDAWTrack,
  type OverlapWarningItem,
  type SpeakerMergeSuggestion,
  type SpeakerSegmentBlock,
} from "../components/SpeakerDAWTrack";

export interface FileAsrPageProps {
  workbench: WorkbenchClient;
  onImportTranscript: (result: { transcript_artifact_id: string; receipt_id: string }) => void;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
}

interface ProofreadWord {
  readonly id: string;
  readonly text: string;
  readonly startMs: number;
  readonly confidence: number;
  readonly isFiller: boolean;
}

const WAVEFORM_PEAKS_72 = Array.from({ length: 72 }, (_, idx) => {
  const wave = Math.abs(Math.sin(idx * 0.37) * 0.65 + Math.cos(idx * 0.19) * 0.25);
  return Number(Math.max(0.12, Math.min(0.96, wave)).toFixed(2));
});

const INITIAL_SEGMENTS: readonly SpeakerSegmentBlock[] = [
  {
    id: "seg-1",
    speakerId: "spk-1",
    speakerLabel: "说话人 A",
    startMs: 0,
    endMs: 6200,
    text: "各位同事下午好，今天核对语音集群季度升级与内网合规清单。",
  },
  {
    id: "seg-2",
    speakerId: "spk-2",
    speakerLabel: "说话人 B",
    startMs: 5600,
    endMs: 12400,
    text: "嗯，模型节点已完成显存预检，声枢语音网关延迟稳定在目标阈值内。",
    lowConfidence: true,
  },
  {
    id: "seg-3",
    speakerId: "spk-3",
    speakerLabel: "说话人 C",
    startMs: 12800,
    endMs: 18000,
    text: "确认下周三前同步发音词典与共享音色库的不可变版本快照。",
  },
];

const INITIAL_OVERLAPS: readonly OverlapWarningItem[] = [
  { id: "ov-1", startMs: 5600, endMs: 6200, speakers: ["说话人 A", "说话人 B"] },
];

const INITIAL_WORDS: readonly ProofreadWord[] = [
  { id: "w-1", text: "各位同事", startMs: 400, confidence: 0.99, isFiller: false },
  { id: "w-2", text: "下午好，", startMs: 1600, confidence: 0.98, isFiller: false },
  { id: "w-3", text: "今天核对", startMs: 3000, confidence: 0.96, isFiller: false },
  { id: "w-4", text: "嗯", startMs: 5700, confidence: 0.91, isFiller: true },
  { id: "w-5", text: "声枢", startMs: 7400, confidence: 0.72, isFiller: false },
  { id: "w-6", text: "语音网关", startMs: 8400, confidence: 0.95, isFiller: false },
  { id: "w-7", text: "延迟稳定，", startMs: 10200, confidence: 0.97, isFiller: false },
  { id: "w-8", text: "啊", startMs: 12600, confidence: 0.88, isFiller: true },
  { id: "w-9", text: "发音词典", startMs: 14200, confidence: 0.76, isFiller: false },
  { id: "w-10", text: "版本快照。", startMs: 16200, confidence: 0.98, isFiller: false },
];

export interface FileAsrInspectorState {
  readonly mergeSuggestion: SpeakerMergeSuggestion | null;
  readonly mergedNote: string | null;
  readonly lexiconNotice: string | null;
}

/**
 * Screen 10: File Transcription & Multi-Track Waveform Proofreading Studio.
 * Composes 72-bar WaveformScrubber, 3-lane SpeakerDAWTrack (Component 07),
 * low-confidence / filler / smooth-vs-verbatim toolbar, and production FileTaskHost.
 */
export function FileAsrPage({ workbench, onImportTranscript, onAuditionTrack }: FileAsrPageProps) {
  const [currentMs, setCurrentMs] = useState(0);
  const [playing, setPlaying] = useState(false);
  const [onlyLowConfidence, setOnlyLowConfidence] = useState(false);
  const [hideFillers, setHideFillers] = useState(true);
  const [verbatimMode, setVerbatimMode] = useState(false);
  const [words, setWords] = useState<readonly ProofreadWord[]>(INITIAL_WORDS);
  const [selectedWordId, setSelectedWordId] = useState<string>("w-5");
  const [editingWord, setEditingWord] = useState(false);
  const [editDraft, setEditDraft] = useState("");
  const [segments, setSegments] = useState<readonly SpeakerSegmentBlock[]>(INITIAL_SEGMENTS);
  const [mergeSuggestions, setMergeSuggestions] = useState<readonly SpeakerMergeSuggestion[]>([
    { fromSpeaker: "说话人 C", toSpeaker: "说话人 A", cosineSimilarity: 0.93 },
  ]);
  const [lexiconNotice, setLexiconNotice] = useState<string | null>(null);

  const visibleWords = useMemo(() => {
    return words.filter((word) => {
      if (hideFillers && !verbatimMode && word.isFiller) return false;
      if (onlyLowConfidence && word.confidence >= 0.85) return false;
      return true;
    });
  }, [words, hideFillers, verbatimMode, onlyLowConfidence]);

  const lowConfidenceWords = useMemo(() => words.filter((word) => word.confidence < 0.85), [words]);
  const fillerCount = useMemo(() => words.filter((word) => word.isFiller).length, [words]);
  const selectedWord = words.find((item) => item.id === selectedWordId) ?? visibleWords[0] ?? null;

  function handleSeek(nextMs: number) {
    setCurrentMs(nextMs);
    onAuditionTrack?.("录音文件转写校对", "72 柱多轨声波", 18000);
  }

  function handleJumpNextLowConfidence() {
    if (lowConfidenceWords.length === 0) return;
    const idx = lowConfidenceWords.findIndex((item) => item.id === selectedWordId);
    const next = lowConfidenceWords[(idx + 1) % lowConfidenceWords.length]!;
    setSelectedWordId(next.id);
    setCurrentMs(next.startMs);
    setEditingWord(false);
  }

  function handleStartEdit() {
    if (!selectedWord) return;
    setEditDraft(selectedWord.text);
    setEditingWord(true);
  }

  function handleCommitEdit() {
    if (!selectedWord || !editDraft.trim()) {
      setEditingWord(false);
      return;
    }
    setWords((prev) =>
      prev.map((item) =>
        item.id === selectedWord.id ? { ...item, text: editDraft.trim(), confidence: 0.99 } : item,
      ),
    );
    setEditingWord(false);
  }

  function handleAddToLexicon() {
    if (!selectedWord) return;
    setLexiconNotice(
      `已将「${selectedWord.text}」加入发音词典待审清单，可在管理端词典页统一发布。`,
    );
  }

  function handleMergeSpeaker(suggestion: SpeakerMergeSuggestion) {
    setSegments((prev) =>
      prev.map((seg) =>
        seg.speakerLabel === suggestion.fromSpeaker
          ? { ...seg, speakerId: "spk-1", speakerLabel: suggestion.toSpeaker }
          : seg,
      ),
    );
    setMergeSuggestions((prev) =>
      prev.filter(
        (item) =>
          item.fromSpeaker !== suggestion.fromSpeaker || item.toSpeaker !== suggestion.toSpeaker,
      ),
    );
  }

  return (
    <div className="wb-page-stack">
      <FileTaskHost
        kind="asr"
        workbench={workbench}
        onImportTranscript={(result) => {
          onImportTranscript({
            transcript_artifact_id: result.transcript_artifact_id,
            receipt_id: result.receipt_id,
          });
        }}
      />

      <section className="wb-panel" aria-label="多轨声波与词级校对台">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">多轨声波与低置信词级校对工作台</h2>
            <p className="wb-section-subtitle">
              点击任意词块或说话人轨道定位声波，按 E 逐字修订，按 Tab 跳转下一低置信词。
            </p>
          </div>
          <div className="wb-action-group" role="toolbar" aria-label="校对过滤与模式工具栏">
            <button
              type="button"
              className="wb-pill-btn"
              aria-pressed={onlyLowConfidence}
              onClick={() => setOnlyLowConfidence((prev) => !prev)}
            >
              仅看低置信度 ({lowConfidenceWords.length})
            </button>
            <button
              type="button"
              className="wb-pill-btn"
              aria-pressed={hideFillers && !verbatimMode}
              onClick={() => {
                setVerbatimMode(false);
                setHideFillers((prev) => !prev);
              }}
            >
              隐藏口语词 ({fillerCount})
            </button>
            <button
              type="button"
              className="wb-pill-btn"
              aria-pressed={verbatimMode}
              onClick={() => setVerbatimMode((prev) => !prev)}
            >
              {verbatimMode ? "逐字原貌" : "顺滑成稿"}
            </button>
            <button
              type="button"
              className="wb-secondary-btn"
              onClick={handleJumpNextLowConfidence}
            >
              下一低置信词 <Kbd keys={["Tab"]} />
            </button>
          </div>
        </div>

        <WaveformScrubber
          label="72 柱录音转写主声波"
          peaks={WAVEFORM_PEAKS_72}
          durationMs={18000}
          currentTimeMs={currentMs}
          playing={playing}
          accent="structural"
          onSeek={handleSeek}
          onTogglePlay={() => {
            setPlaying((prev) => !prev);
            onAuditionTrack?.("录音文件转写校对", "72 柱多轨声波", 18000);
          }}
        />

        <SpeakerDAWTrack
          durationMs={18000}
          currentTimeMs={currentMs}
          segments={segments}
          overlapWarnings={INITIAL_OVERLAPS}
          mergeSuggestions={mergeSuggestions}
          onSeek={handleSeek}
          onMergeSpeaker={handleMergeSpeaker}
        />

        <div
          className="wb-word-flow"
          role="group"
          aria-label="词级校对正文流"
          onKeyDown={(event) => {
            if (event.key.toLowerCase() === "e" && !editingWord) {
              event.preventDefault();
              handleStartEdit();
            }
          }}
        >
          {visibleWords.map((word) => (
            <button
              key={word.id}
              type="button"
              className="wb-word-btn"
              data-low-confidence={word.confidence < 0.85 ? "true" : "false"}
              data-selected={selectedWord?.id === word.id ? "true" : "false"}
              onClick={() => {
                setSelectedWordId(word.id);
                handleSeek(word.startMs);
                setEditingWord(false);
              }}
            >
              {word.text}
            </button>
          ))}
        </div>

        {selectedWord ? (
          <div className="wb-action-bar">
            <span className="wb-mono-meta">
              当前词「{selectedWord.text}」· 置信度 {Math.round(selectedWord.confidence * 100)}%
            </span>
            <div className="wb-action-group">
              {editingWord ? (
                <>
                  <input
                    type="text"
                    className="wb-field-input"
                    aria-label="修订当前词文本"
                    value={editDraft}
                    onChange={(event) => setEditDraft(event.target.value)}
                  />
                  <button type="button" className="wb-primary-btn" onClick={handleCommitEdit}>
                    确认修订
                  </button>
                </>
              ) : (
                <button type="button" className="wb-secondary-btn" onClick={handleStartEdit}>
                  逐字编辑 <Kbd keys={["E"]} />
                </button>
              )}
              <button type="button" className="wb-secondary-btn" onClick={handleAddToLexicon}>
                加入发音词典
              </button>
            </div>
          </div>
        ) : null}

        {lexiconNotice ? (
          <p role="status" className="wb-status-box">
            {lexiconNotice}
          </p>
        ) : null}
      </section>
    </div>
  );
}

export function FileAsrInspector() {
  return (
    <>
      <section className="wb-inspector-section" aria-label="声纹相似度合并说明">
        <h3 className="wb-inspector-heading">说话人声纹合并规则</h3>
        <p className="wb-empty-hint">
          余弦相似度高于 90%
          的分段会在左侧声纹轨道自动提示一键合并，合并仅更新工作台校对投影，不改动原始音频资产。
        </p>
      </section>

      <section className="wb-inspector-section" aria-label="键盘校对速查卡">
        <h3 className="wb-inspector-heading">键盘校对速查</h3>
        <dl className="wb-shortcut-list">
          <dt>
            <Kbd keys={["Space"]} />
          </dt>
          <dd>播放 / 暂停当前校对音频</dd>
          <dt>
            <Kbd keys={["J", "L"]} />
          </dt>
          <dd>回退 / 快进 3 秒</dd>
          <dt>
            <Kbd keys={["E"]} />
          </dt>
          <dd>编辑当前选中词块</dd>
          <dt>
            <Kbd keys={["Tab"]} />
          </dt>
          <dd>跳转下一低置信待复核词</dd>
        </dl>
      </section>
    </>
  );
}
