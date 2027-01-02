export interface VoicePersonaAvatarProps {
  voiceId: string;
  name?: string;
  size?: number;
  decorative?: boolean;
  className?: string;
}

interface AvatarPalette {
  surfaceVar: string;
  ringVar: string;
  pulseVar: string;
}

const DEFAULT_PALETTE: AvatarPalette = {
  surfaceVar: "var(--nexus-soft-chip)",
  ringVar: "var(--nexus-primary)",
  pulseVar: "var(--nexus-secondary)",
};

const PALETTES: readonly AvatarPalette[] = [
  DEFAULT_PALETTE,
  {
    surfaceVar: "var(--nexus-voice-bg)",
    ringVar: "var(--nexus-voice)",
    pulseVar: "var(--nexus-color-voice-text)",
  },
  {
    surfaceVar: "var(--nexus-tier-fast-bg)",
    ringVar: "var(--nexus-tier-fast)",
    pulseVar: "var(--nexus-primary)",
  },
  {
    surfaceVar: "var(--nexus-tier-ref-bg)",
    ringVar: "var(--nexus-tier-ref)",
    pulseVar: "var(--nexus-secondary)",
  },
  {
    surfaceVar: "var(--nexus-green-bg)",
    ringVar: "var(--nexus-green)",
    pulseVar: "var(--nexus-tier-fast)",
  },
  {
    surfaceVar: "var(--nexus-pedestal)",
    ringVar: "var(--nexus-slate)",
    pulseVar: "var(--nexus-voice)",
  },
] as const;

function fnv1aHash(input: string): number {
  let hash = 2166136261;
  for (let i = 0; i < input.length; i++) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
}

/**
 * Shared Component 05: Deterministic 6-palette concentric acoustic-wave pure SVG
 * voice persona avatar (zero external images, 100% design token variables).
 */
export function VoicePersonaAvatar({
  voiceId,
  name,
  size = 40,
  decorative = false,
  className,
}: VoicePersonaAvatarProps) {
  const hash = fnv1aHash(voiceId || "default-voice");
  const palette = PALETTES[hash % PALETTES.length] ?? DEFAULT_PALETTE;
  const bar1 = 4 + (hash % 4);
  const bar2 = 7 + ((hash >> 3) % 5);
  const bar3 = 10 + ((hash >> 6) % 5);

  const y1Top = 20 - bar1;
  const y1Bot = 20 + bar1;
  const y2Top = 20 - bar2;
  const y2Bot = 20 + bar2;
  const y3Top = 20 - bar3;
  const y3Bot = 20 + bar3;

  return (
    <svg
      viewBox="0 0 40 40"
      width={size}
      height={size}
      fill="none"
      className={className ? `ws-voice-avatar ${className}` : "ws-voice-avatar"}
      role={decorative ? undefined : "img"}
      aria-label={decorative ? undefined : (name ?? voiceId)}
      aria-hidden={decorative ? "true" : undefined}
    >
      <rect width="40" height="40" rx="12" fill={palette.surfaceVar} />
      <circle
        cx="20"
        cy="20"
        r="14"
        stroke={palette.ringVar}
        strokeOpacity="0.32"
        strokeWidth="1.5"
        strokeDasharray="62 18"
        transform={`rotate(${(hash % 60) - 30} 20 20)`}
      />
      <path
        d={`M12 ${y1Top}V${y1Bot}M16 ${y2Top}V${y2Bot}M20 ${y3Top}V${y3Bot}M24 ${y2Top}V${y2Bot}M28 ${y1Top}V${y1Bot}`}
        stroke={palette.pulseVar}
        strokeWidth="2.2"
        strokeLinecap="round"
      />
    </svg>
  );
}
