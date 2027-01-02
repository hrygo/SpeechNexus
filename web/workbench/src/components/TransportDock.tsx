import { Kbd } from "@speechnexus/shared";

export interface TransportDockTrack {
  readonly title: string;
  readonly sourceLabel: string;
  readonly durationMs: number;
  readonly peaks?: readonly number[];
}

export interface TransportDockProps {
  track: TransportDockTrack;
  currentTimeMs: number;
  playing: boolean;
  playbackRate: number;
  volume: number;
  statusLabel?: string;
  onTogglePlay: () => void;
  onSeek: (nextMs: number) => void;
  onRateChange: (nextRate: number) => void;
  onVolumeChange: (nextVolume: number) => void;
}

const RATES = [0.75, 1.0, 1.25, 1.5, 2.0] as const;
const DEFAULT_PEAKS = [
  0.22, 0.36, 0.54, 0.42, 0.78, 0.64, 0.85, 0.48, 0.34, 0.62, 0.74, 0.9, 0.52, 0.4, 0.66, 0.82,
  0.58, 0.38, 0.44, 0.7, 0.6, 0.32, 0.48, 0.28,
] as const;

function formatClock(ms: number): string {
  const clamped = Math.max(0, Math.round(ms));
  const totalSec = Math.floor(clamped / 1000);
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

function buildMiniWavePath(peaks: readonly number[], width: number, height: number): string {
  const count = Math.max(1, peaks.length);
  const midY = height / 2;
  const maxAmp = midY - 2;
  const step = width / count;
  const segments: string[] = [];
  for (let i = 0; i < count; i++) {
    const norm = Math.max(0.12, Math.min(1, Math.abs(peaks[i] ?? 0.2)));
    const amp = norm * maxAmp;
    const x = Number((i * step + step / 2).toFixed(1));
    segments.push(`M${x} ${(midY - amp).toFixed(1)}V${(midY + amp).toFixed(1)}`);
  }
  return segments.join(" ");
}

/**
 * Persistent 48px bottom audio transport dock mounted across Speech Workbench
 * screens. Synchronizes keyboard shortcuts (-3s / Space / +3s), inline SVG
 * waveform progress, playback rate, and intranet status without layout overflow.
 */
export function TransportDock({
  track,
  currentTimeMs,
  playing,
  playbackRate,
  volume,
  statusLabel = "内网音频通道就绪",
  onTogglePlay,
  onSeek,
  onRateChange,
  onVolumeChange,
}: TransportDockProps) {
  const safeDuration = Math.max(1000, track.durationMs);
  const clampedMs = Math.max(0, Math.min(safeDuration, currentTimeMs));
  const progressRatio = clampedMs / safeDuration;
  const peaks = track.peaks && track.peaks.length > 0 ? track.peaks : DEFAULT_PEAKS;
  const width = 200;
  const height = 24;
  const wavePath = buildMiniWavePath(peaks, width, height);

  function handleCycleRate() {
    const index = RATES.findIndex((item) => Math.abs(item - playbackRate) < 0.01);
    const next = RATES[(index + 1) % RATES.length] ?? 1.0;
    onRateChange(next);
  }

  function handleScrubClick(event: React.MouseEvent<HTMLDivElement>) {
    const rect = event.currentTarget.getBoundingClientRect();
    if (rect.width <= 0) return;
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width));
    onSeek(Math.round(ratio * safeDuration));
  }

  function handleScrubKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    const key = event.key.toLowerCase();
    if (key === "arrowleft" || key === "j") {
      event.preventDefault();
      onSeek(Math.max(0, clampedMs - 3000));
    } else if (key === "arrowright" || key === "l") {
      event.preventDefault();
      onSeek(Math.min(safeDuration, clampedMs + 3000));
    } else if (event.key === " ") {
      event.preventDefault();
      onTogglePlay();
    }
  }

  return (
    <div className="wb-transport-dock" role="toolbar" aria-label="试听传输控制坞">
      <div className="wb-transport-controls" role="group" aria-label="播放控制">
        <button
          type="button"
          className="wb-transport-btn"
          aria-label="-3s 快退 3 秒"
          onClick={() => onSeek(Math.max(0, clampedMs - 3000))}
        >
          -3s
        </button>
        <button
          type="button"
          className="wb-transport-btn wb-transport-play"
          aria-label={playing ? "暂停试听" : "播放试听"}
          aria-pressed={playing}
          onClick={onTogglePlay}
        >
          {playing ? "暂停" : "播放"}
        </button>
        <button
          type="button"
          className="wb-transport-btn"
          aria-label="+3s 快进 3 秒"
          onClick={() => onSeek(Math.min(safeDuration, clampedMs + 3000))}
        >
          +3s
        </button>
      </div>

      <div className="wb-transport-track-meta">
        <span className="wb-transport-title">{track.title}</span>
        <span className="wb-transport-source">{track.sourceLabel}</span>
      </div>

      <div
        className="wb-transport-scrubber"
        role="slider"
        tabIndex={0}
        aria-label="试听进度"
        aria-valuemin={0}
        aria-valuemax={safeDuration}
        aria-valuenow={clampedMs}
        aria-valuetext={`${formatClock(clampedMs)} / ${formatClock(safeDuration)}`}
        onClick={handleScrubClick}
        onKeyDown={handleScrubKeyDown}
      >
        <svg viewBox={`0 0 ${width} ${height}`} className="wb-transport-svg" aria-hidden="true">
          <path
            d={wavePath}
            stroke="var(--waveform-wave)"
            strokeWidth="2"
            strokeLinecap="round"
            fill="none"
          />
          <line
            x1={(progressRatio * width).toFixed(1)}
            y1="1"
            x2={(progressRatio * width).toFixed(1)}
            y2={height - 1}
            stroke="var(--nexus-voice)"
            strokeWidth="2"
          />
        </svg>
      </div>

      <span className="wb-transport-clock">
        {formatClock(clampedMs)} / {formatClock(safeDuration)}
      </span>

      <div className="wb-transport-right" role="group" aria-label="倍速与音量">
        <button
          type="button"
          className="wb-transport-rate"
          aria-label={`${playbackRate}x 切换播放倍速`}
          onClick={handleCycleRate}
        >
          {playbackRate}x
        </button>
        <label className="wb-transport-volume">
          <span className="visually-hidden">试听音量</span>
          <input
            type="range"
            min={0}
            max={100}
            value={volume}
            aria-label="试听音量"
            onChange={(event) => onVolumeChange(Number(event.target.value))}
          />
        </label>
        <span className="wb-transport-badge">
          {statusLabel} <Kbd keys={["Space"]} />
        </span>
      </div>
    </div>
  );
}
