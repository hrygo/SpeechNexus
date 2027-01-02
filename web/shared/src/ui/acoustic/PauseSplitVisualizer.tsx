import { useState } from "react";

export interface PauseSplitSegment {
  id: string;
  text: string;
  startMs: number;
  endMs: number;
  pauseAfterMs: number;
}

export interface PauseSplitVisualizerProps {
  thresholdMs: number;
  segments: readonly PauseSplitSegment[];
  mode?: "before" | "after";
  onModeChange?: (mode: "before" | "after") => void;
  onAuditionSegment?: (segmentId: string) => void;
}

/**
 * Shared Component 08: Non-destructive silence pause-threshold sentence-splitting
 * visualizer supporting Before/After comparison and per-segment audition.
 */
export function PauseSplitVisualizer({
  thresholdMs,
  segments,
  mode,
  onModeChange,
  onAuditionSegment,
}: PauseSplitVisualizerProps) {
  const [uncontrolledMode, setUncontrolledMode] = useState<"before" | "after">("after");
  const activeMode = mode ?? uncontrolledMode;

  const splitCount = segments.filter((seg) => seg.pauseAfterMs >= thresholdMs).length;
  const totalDuration = Math.max(
    1,
    segments.reduce(
      (acc, seg) => acc + Math.max(100, seg.endMs - seg.startMs) + seg.pauseAfterMs,
      0,
    ),
  );

  function selectMode(next: "before" | "after") {
    if (onModeChange) {
      onModeChange(next);
    } else {
      setUncontrolledMode(next);
    }
  }

  return (
    <section className="ws-pause-split" aria-label="静音停顿切句可视化预览">
      <div className="ws-pause-header">
        <div className="ws-pause-meta">
          <strong>静音切句阈值 {thresholdMs} ms</strong>
          <span>
            共 {segments.length} 语段 · 触发切句 {splitCount} 处
          </span>
        </div>
        <div className="ws-segmented" role="group" aria-label="处理前后对比">
          <button
            type="button"
            className="ws-segmented-btn"
            aria-pressed={activeMode === "before"}
            onClick={() => selectMode("before")}
          >
            处理前原貌
          </button>
          <button
            type="button"
            className="ws-segmented-btn"
            aria-pressed={activeMode === "after"}
            onClick={() => selectMode("after")}
          >
            切句降噪后
          </button>
        </div>
      </div>

      <div className="ws-pause-timeline" data-mode={activeMode}>
        {segments.map((seg, index) => {
          const isSplit = seg.pauseAfterMs >= thresholdMs;
          const speechMs = Math.max(100, seg.endMs - seg.startMs);
          const widthPct = Math.max(8, Math.round((speechMs / totalDuration) * 100));
          const displayPauseMs =
            activeMode === "after" && isSplit
              ? Math.min(seg.pauseAfterMs, thresholdMs)
              : seg.pauseAfterMs;

          return (
            <div key={seg.id} className="ws-pause-chunk" style={{ flexGrow: widthPct }}>
              <button
                type="button"
                className="ws-pause-speech-pill"
                data-split-after={isSplit ? "true" : "false"}
                onClick={() => onAuditionSegment?.(seg.id)}
                title={`${seg.text}（${speechMs} ms）`}
              >
                <span className="ws-pause-seg-index">S{index + 1}</span>
                <span className="ws-pause-seg-text">{seg.text}</span>
              </button>
              {seg.pauseAfterMs > 0 ? (
                <span
                  className="ws-pause-gap"
                  data-split={isSplit ? "true" : "false"}
                  title={
                    isSplit
                      ? `超过阈值 ${thresholdMs} ms，自动切句（原静音 ${seg.pauseAfterMs} ms）`
                      : `句内气口 ${seg.pauseAfterMs} ms，保留连贯`
                  }
                >
                  {displayPauseMs}ms
                </span>
              ) : null}
            </div>
          );
        })}
      </div>
    </section>
  );
}
