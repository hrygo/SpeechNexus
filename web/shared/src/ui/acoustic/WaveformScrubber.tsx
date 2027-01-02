import { useId } from "react";
import { Kbd } from "../shell/Kbd";

export interface WaveformScrubberProps {
  label: string;
  peaks: readonly number[];
  durationMs: number;
  currentTimeMs: number;
  playing?: boolean;
  trimRangeMs?: readonly [number, number];
  stepMs?: number;
  accent?: "structural" | "voice";
  disabled?: boolean;
  onSeek: (nextTimeMs: number) => void;
  onTogglePlay?: () => void;
}

function formatTimecode(ms: number): string {
  const safe = Math.max(0, Math.round(ms));
  const totalSeconds = Math.floor(safe / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  const tenths = Math.floor((safe % 1000) / 100);
  return `${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}.${tenths}`;
}

function buildMirroredWavePath(peaks: readonly number[], width: number, height: number): string {
  const count = Math.max(1, peaks.length);
  const midY = height / 2;
  const maxAmp = midY - 2;
  const step = width / count;
  const commands: string[] = [];
  for (let i = 0; i < count; i++) {
    const raw = peaks[i] ?? 0;
    const norm = Math.max(0.08, Math.min(1, Number.isFinite(raw) ? Math.abs(raw) : 0.08));
    const amp = norm * maxAmp;
    const x = Number((i * step + step / 2).toFixed(2));
    const yTop = Number((midY - amp).toFixed(2));
    const yBottom = Number((midY + amp).toFixed(2));
    commands.push(`M${x} ${yTop}V${yBottom}`);
  }
  return commands.join(" ");
}

/**
 * Shared Component 03: Symmetrical mirrored inline SVG waveform scrubber with
 * optional warm-amber silence trim boundaries and keyboard transport (-3s / Space / +3s).
 */
export function WaveformScrubber({
  label,
  peaks,
  durationMs,
  currentTimeMs,
  playing = false,
  trimRangeMs,
  stepMs = 3000,
  accent = "structural",
  disabled = false,
  onSeek,
  onTogglePlay,
}: WaveformScrubberProps) {
  const clipId = `ws-wave-played-${useId().replace(/:/g, "")}`;
  const safeDuration = Math.max(1, durationMs);
  const clampedCurrent = Math.max(0, Math.min(safeDuration, currentTimeMs));
  const progressRatio = clampedCurrent / safeDuration;
  const width = 480;
  const height = 56;
  const wavePath = buildMirroredWavePath(peaks.length > 0 ? peaks : [0.1], width, height);
  const playedWidth = Number((progressRatio * width).toFixed(2));
  const playedStrokeVar = accent === "voice" ? "var(--nexus-voice)" : "var(--waveform-played)";

  const trimStartX = trimRangeMs
    ? Number((Math.max(0, Math.min(1, trimRangeMs[0] / safeDuration)) * width).toFixed(2))
    : null;
  const trimEndX = trimRangeMs
    ? Number((Math.max(0, Math.min(1, trimRangeMs[1] / safeDuration)) * width).toFixed(2))
    : null;

  function seekTo(nextMs: number) {
    if (disabled) return;
    onSeek(Math.max(0, Math.min(safeDuration, Math.round(nextMs))));
  }

  function handleTogglePlay() {
    if (disabled) return;
    onTogglePlay?.();
  }

  function handleTrackClick(event: React.MouseEvent<HTMLDivElement>) {
    if (disabled) return;
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    seekTo(ratio * safeDuration);
  }

  function handleTrackKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    if (disabled) return;
    const key = event.key.toLowerCase();
    if (key === "arrowleft" || key === "j") {
      event.preventDefault();
      seekTo(clampedCurrent - stepMs);
      return;
    }
    if (key === "arrowright" || key === "l") {
      event.preventDefault();
      seekTo(clampedCurrent + stepMs);
      return;
    }
    if (key === "home") {
      event.preventDefault();
      seekTo(0);
      return;
    }
    if (key === "end") {
      event.preventDefault();
      seekTo(safeDuration);
      return;
    }
    if (event.key === " " || key === "spacebar") {
      event.preventDefault();
      handleTogglePlay();
    }
  }

  return (
    <div className="ws-waveform" data-accent={accent} data-disabled={disabled ? "true" : undefined}>
      <div className="ws-waveform-controls">
        <button
          type="button"
          className="ws-wave-btn"
          disabled={disabled}
          title={`回退 ${Math.round(stepMs / 1000)} 秒 (J)`}
          onClick={() => seekTo(clampedCurrent - stepMs)}
        >
          <span>-{Math.round(stepMs / 1000)}s</span>
          <Kbd keys={["J"]} />
        </button>

        {onTogglePlay ? (
          <button
            type="button"
            className="ws-wave-btn ws-wave-btn--primary"
            disabled={disabled}
            title={playing ? "暂停播放 (Space)" : "开始播放 (Space)"}
            aria-pressed={playing}
            onClick={handleTogglePlay}
          >
            <span>{playing ? "暂停播放" : "开始播放"}</span>
            <Kbd keys={["Space"]} />
          </button>
        ) : null}

        <button
          type="button"
          className="ws-wave-btn"
          disabled={disabled}
          title={`快进 ${Math.round(stepMs / 1000)} 秒 (L)`}
          onClick={() => seekTo(clampedCurrent + stepMs)}
        >
          <span>+{Math.round(stepMs / 1000)}s</span>
          <Kbd keys={["L"]} />
        </button>

        <span className="ws-waveform-time" aria-live="off">
          {formatTimecode(clampedCurrent)} / {formatTimecode(safeDuration)}
        </span>

        {trimRangeMs ? (
          <span className="ws-waveform-trim-readout">
            裁剪区间 {formatTimecode(trimRangeMs[0])} — {formatTimecode(trimRangeMs[1])}
          </span>
        ) : null}
      </div>

      <div
        className="ws-waveform-track"
        role="slider"
        tabIndex={disabled ? -1 : 0}
        aria-label={label}
        aria-disabled={disabled ? "true" : undefined}
        aria-valuemin={0}
        aria-valuemax={safeDuration}
        aria-valuenow={clampedCurrent}
        aria-valuetext={`${formatTimecode(clampedCurrent)}，总时长 ${formatTimecode(safeDuration)}`}
        onClick={handleTrackClick}
        onKeyDown={handleTrackKeyDown}
      >
        <svg viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" aria-hidden="true">
          <defs>
            <clipPath id={clipId}>
              <rect x="0" y="0" width={playedWidth} height={height} />
            </clipPath>
          </defs>
          {trimStartX !== null && trimEndX !== null ? (
            <rect
              x={trimStartX}
              y="0"
              width={Math.max(0, trimEndX - trimStartX)}
              height={height}
              fill="var(--waveform-region-select)"
            />
          ) : null}
          <path
            d={wavePath}
            fill="none"
            stroke="var(--waveform-wave)"
            strokeWidth="3"
            strokeLinecap="round"
          />
          <path
            d={wavePath}
            fill="none"
            stroke={playedStrokeVar}
            strokeWidth="3"
            strokeLinecap="round"
            clipPath={`url(#${clipId})`}
          />
          {trimStartX !== null && trimEndX !== null ? (
            <>
              <line
                x1={trimStartX}
                y1="0"
                x2={trimStartX}
                y2={height}
                stroke="var(--nexus-voice-border)"
                strokeWidth="2"
              />
              <line
                x1={trimEndX}
                y1="0"
                x2={trimEndX}
                y2={height}
                stroke="var(--nexus-voice-border)"
                strokeWidth="2"
              />
            </>
          ) : null}
          <line
            x1={playedWidth}
            y1="0"
            x2={playedWidth}
            y2={height}
            stroke="var(--waveform-cursor)"
            strokeWidth="2"
          />
        </svg>
      </div>
    </div>
  );
}
