import { VoicePersonaAvatar, WaveformScrubber } from "@speechnexus/shared";
import type { AcousticProfile3D } from "../api/workbench-studio-client";

export interface DesignCandidateItem {
  readonly candidateId: string;
  readonly label: string;
  readonly seed: number;
  readonly tags: readonly string[];
  readonly profile: AcousticProfile3D;
  readonly peaks: readonly number[];
  readonly durationMs: number;
  readonly status: "ready" | "contract";
}

export interface CandidateAuditionCardProps {
  candidate: DesignCandidateItem;
  selected: boolean;
  inCompare: boolean;
  playing: boolean;
  currentTimeMs: number;
  onSelect: (candidateId: string) => void;
  onToggleCompare: (candidateId: string) => void;
  onSeek: (candidateId: string, nextMs: number) => void;
  onTogglePlay: (candidateId: string) => void;
}

interface MeterDimension {
  readonly label: string;
  readonly value: number;
}

function toPercent(value: number): number {
  if (!Number.isFinite(value)) return 0;
  const scaled = value <= 1 ? value * 100 : value;
  return Math.max(0, Math.min(100, Math.round(scaled)));
}

/**
 * Workbench Component 09: Voice Design candidate audition card with deterministic
 * 3D acoustic profile meters (warmth, brightness, pace), seed badge, waveform
 * playback, and refinement / A-B blind comparison actions.
 */
export function CandidateAuditionCard({
  candidate,
  selected,
  inCompare,
  playing,
  currentTimeMs,
  onSelect,
  onToggleCompare,
  onSeek,
  onTogglePlay,
}: CandidateAuditionCardProps) {
  const dimensions: readonly MeterDimension[] = [
    { label: "温暖度", value: toPercent(candidate.profile.warmth) },
    { label: "明亮度", value: toPercent(candidate.profile.brightness) },
    { label: "节奏感", value: toPercent(candidate.profile.pace) },
  ];

  return (
    <article
      className="wb-candidate-card"
      data-selected={selected ? "true" : "false"}
      aria-label={`音色候选 ${candidate.label}`}
    >
      <div className="wb-candidate-head">
        <div className="wb-candidate-identity">
          <VoicePersonaAvatar voiceId={candidate.candidateId} size={36} decorative />
          <div>
            <h3 className="wb-card-title">{candidate.label}</h3>
            <span className="wb-mono-meta">seed #{candidate.seed}</span>
          </div>
        </div>
        <span className="wb-tag-pill">
          {candidate.status === "ready" ? "已生成样本" : "契约待生成"}
        </span>
      </div>

      <div className="wb-candidate-tags">
        {candidate.tags.map((tag) => (
          <span key={tag} className="wb-chip">
            {tag}
          </span>
        ))}
      </div>

      <div className="wb-candidate-meters">
        {dimensions.map((dim) => (
          <div key={dim.label} className="wb-meter-row">
            <span className="wb-meter-label">{dim.label}</span>
            <div
              className="wb-meter-track"
              role="meter"
              aria-label={`${candidate.label} ${dim.label}`}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-valuenow={dim.value}
              aria-valuetext={`${dim.value}%`}
            >
              <span className="wb-meter-fill" style={{ width: `${dim.value}%` }} />
            </div>
            <span className="wb-meter-value">{dim.value}%</span>
          </div>
        ))}
      </div>

      <WaveformScrubber
        label={`${candidate.label} 声波试听`}
        peaks={candidate.peaks}
        durationMs={candidate.durationMs}
        currentTimeMs={currentTimeMs}
        playing={playing}
        accent="voice"
        onSeek={(ms) => onSeek(candidate.candidateId, ms)}
        onTogglePlay={() => onTogglePlay(candidate.candidateId)}
      />

      <div className="wb-candidate-actions">
        <button
          type="button"
          className="wb-voice-btn"
          aria-pressed={selected}
          onClick={() => onSelect(candidate.candidateId)}
        >
          {selected ? "已选为微调基底" : "以此微调"}
        </button>
        <button
          type="button"
          className="wb-secondary-btn"
          aria-pressed={inCompare}
          onClick={() => onToggleCompare(candidate.candidateId)}
        >
          {inCompare ? "移出 A/B 对比" : "加入 A/B 对比"}
        </button>
      </div>
    </article>
  );
}
