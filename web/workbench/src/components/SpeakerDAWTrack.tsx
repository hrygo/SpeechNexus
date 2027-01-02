export interface SpeakerSegmentBlock {
  readonly id: string;
  readonly speakerId: string;
  readonly speakerLabel: string;
  readonly startMs: number;
  readonly endMs: number;
  readonly text: string;
  readonly lowConfidence?: boolean;
}

export interface OverlapWarningItem {
  readonly id: string;
  readonly startMs: number;
  readonly endMs: number;
  readonly speakers: readonly string[];
}

export interface SpeakerMergeSuggestion {
  readonly fromSpeaker: string;
  readonly toSpeaker: string;
  readonly cosineSimilarity: number;
}

export interface SpeakerDAWTrackProps {
  durationMs: number;
  currentTimeMs: number;
  segments: readonly SpeakerSegmentBlock[];
  overlapWarnings?: readonly OverlapWarningItem[];
  mergeSuggestions?: readonly SpeakerMergeSuggestion[];
  onSeek: (timeMs: number) => void;
  onMergeSpeaker?: (suggestion: SpeakerMergeSuggestion) => void;
}

const SPEAKER_COLOR_VARS = [
  "var(--speaker-1)",
  "var(--speaker-2)",
  "var(--speaker-3)",
  "var(--speaker-4)",
] as const;

function formatSec(ms: number): string {
  const sec = Math.max(0, ms) / 1000;
  return `${sec.toFixed(1)}s`;
}

/**
 * Workbench Component 07: Multi-speaker color-coded DAW timeline lanes with
 * keyboard-focusable segment blocks, explicit overlap warning badges (HTML text,
 * zero SVG <text> overlays), and speaker voiceprint merge entrypoints.
 */
export function SpeakerDAWTrack({
  durationMs,
  currentTimeMs,
  segments,
  overlapWarnings = [],
  mergeSuggestions = [],
  onSeek,
  onMergeSpeaker,
}: SpeakerDAWTrackProps) {
  const safeDuration = Math.max(1000, durationMs);
  const speakers: { id: string; label: string; items: SpeakerSegmentBlock[] }[] = [];
  const speakerIndex = new Map<string, number>();

  for (const seg of segments) {
    const existing = speakerIndex.get(seg.speakerId);
    if (existing !== undefined) {
      speakers[existing]?.items.push(seg);
    } else {
      speakerIndex.set(seg.speakerId, speakers.length);
      speakers.push({ id: seg.speakerId, label: seg.speakerLabel, items: [seg] });
    }
  }

  return (
    <section className="wb-daw-panel" aria-label="多说话人时间轴轨">
      <div className="wb-daw-header">
        <h3 className="wb-card-title">多说话人声纹轨道</h3>
        <span className="wb-mono-meta">
          共 {speakers.length} 位说话人 · 当前定位 {formatSec(currentTimeMs)}
        </span>
      </div>

      {speakers.length === 0 ? (
        <p className="wb-empty-hint">加载或完成文件转写后展示分说话人时间轴轨与重叠区间。</p>
      ) : (
        <div className="wb-daw-lanes">
          {speakers.map((lane, idx) => {
            const laneVar =
              SPEAKER_COLOR_VARS[idx % SPEAKER_COLOR_VARS.length] ?? "var(--speaker-1)";
            return (
              <div key={lane.id} className="wb-daw-lane">
                <div className="wb-daw-lane-label">
                  <span
                    className="wb-daw-dot"
                    style={{ backgroundColor: laneVar }}
                    aria-hidden="true"
                  />
                  <span>{lane.label}</span>
                </div>
                <div className="wb-daw-lane-track">
                  {lane.items.map((item) => {
                    const leftPct = Math.max(0, Math.min(96, (item.startMs / safeDuration) * 100));
                    const widthPct = Math.max(
                      4,
                      Math.min(100 - leftPct, ((item.endMs - item.startMs) / safeDuration) * 100),
                    );
                    const isActive = currentTimeMs >= item.startMs && currentTimeMs <= item.endMs;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        className="wb-daw-segment"
                        data-active={isActive ? "true" : "false"}
                        data-low-confidence={item.lowConfidence ? "true" : "false"}
                        style={{
                          left: `${leftPct.toFixed(1)}%`,
                          width: `${widthPct.toFixed(1)}%`,
                          borderColor: laneVar,
                        }}
                        aria-label={`${lane.label} ${formatSec(item.startMs)} 至 ${formatSec(item.endMs)}：${item.text}`}
                        onClick={() => onSeek(item.startMs)}
                      >
                        <span className="wb-daw-seg-text">{item.text}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {overlapWarnings.length > 0 ? (
        <div className="wb-daw-warnings" role="group" aria-label="交叉重叠发言警示">
          {overlapWarnings.map((warn) => (
            <button
              key={warn.id}
              type="button"
              className="wb-overlap-pill"
              onClick={() => onSeek(warn.startMs)}
            >
              交叉发言 {formatSec(warn.startMs)}–{formatSec(warn.endMs)}（
              {warn.speakers.join(" / ")}）
            </button>
          ))}
        </div>
      ) : null}

      {mergeSuggestions.length > 0 ? (
        <div className="wb-daw-merge-row" role="group" aria-label="声纹合并建议">
          {mergeSuggestions.map((item) => {
            const pct = Math.round(item.cosineSimilarity * 100);
            return (
              <div key={`${item.fromSpeaker}-${item.toSpeaker}`} className="wb-merge-chip">
                <span>
                  建议合并 <strong>{item.fromSpeaker}</strong> → <strong>{item.toSpeaker}</strong>
                  （声纹相似度 {pct}%）
                </span>
                {onMergeSpeaker ? (
                  <button
                    type="button"
                    className="wb-secondary-btn"
                    onClick={() => onMergeSpeaker(item)}
                  >
                    合并为同一说话人
                  </button>
                ) : null}
              </div>
            );
          })}
        </div>
      ) : null}
    </section>
  );
}
