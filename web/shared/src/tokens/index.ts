/**
 * SpeechNexus Typed Design Tokens & Contracts
 */

export type NexusTone = "admin" | "workbench";

export type CapabilityState = "ready" | "contract" | "planned";

export interface BrandIdentity {
  name: string;
  cnName: string;
  archetype: string;
  sloganCn: string;
  sloganEn: string;
}

export const BRAND_IDENTITY: BrandIdentity = {
  name: "SpeechNexus",
  cnName: "声枢",
  archetype: "Acoustic Hub",
  sloganCn: "自部署的语音服务与创作中枢",
  sloganEn: "Self-Hosted Speech Engine & Studio",
} as const;

export interface ToneConfig {
  tone: NexusTone;
  name: string;
  role: string;
  accentVar: string;
  accentDarkVar: string;
  description: string;
}

export const TONE_CONFIG: Record<NexusTone, ToneConfig> = {
  admin: {
    tone: "admin",
    name: "AdminUI",
    role: "运行事实管理",
    accentVar: "var(--nexus-color-structural-primary)",
    accentDarkVar: "var(--nexus-color-structural-dark)",
    description:
      "Enterprise Fleet & Observability — 节点拓扑、运行监控、模型绑定、算力预算与异常恢复",
  },
  workbench: {
    tone: "workbench",
    name: "个人语音工作台",
    role: "语音任务集中完成",
    accentVar: "var(--nexus-color-voice-primary)",
    accentDarkVar: "var(--nexus-color-voice-dark)",
    description:
      "Enterprise Acoustic Studio — 录音转写校对、分段配音、音色设计与克隆、实时会议字幕与智能纪要",
  },
} as const;

export const STATE_LABELS: Record<CapabilityState, string> = {
  ready: "基础就绪",
  contract: "契约已交付",
  planned: "后续阶段",
} as const;

export const NEXUS_TOKENS = {
  colors: {
    neutralWhite: "var(--nexus-color-neutral-white)",
    neutralCanvas: "var(--nexus-color-neutral-canvas)",
    neutralRecessed: "var(--nexus-color-neutral-recessed)",
    neutralPedestal: "var(--nexus-color-neutral-pedestal)",
    neutralSubtle: "var(--nexus-color-neutral-subtle)",
    neutralBorder: "var(--nexus-color-neutral-border)",
    neutralBorderStrong: "var(--nexus-color-neutral-border-strong)",
    neutralMuted: "var(--nexus-color-neutral-muted)",
    neutralSlate: "var(--nexus-color-neutral-slate)",
    neutralInk: "var(--nexus-color-neutral-ink)",
    neutralDarkCanvas: "var(--nexus-color-neutral-dark-canvas)",
    neutralDarkSurface: "var(--nexus-color-neutral-dark-surface)",
    neutralDarkRaised: "var(--nexus-color-neutral-dark-raised)",
    neutralDarkOverlay: "var(--nexus-color-neutral-dark-overlay)",
    neutralDarkMuted: "var(--nexus-color-neutral-dark-muted)",
    neutralDarkSlate: "var(--nexus-color-neutral-dark-slate)",
    neutralDarkInk: "var(--nexus-color-neutral-dark-ink)",
    structuralHover: "var(--nexus-color-structural-hover)",
    structuralPrimary: "var(--nexus-color-structural-primary)",
    structuralSecondary: "var(--nexus-color-structural-secondary)",
    structuralSoft: "var(--nexus-color-structural-soft)",
    structuralDark: "var(--nexus-color-structural-dark)",
    structuralDarkAccent: "var(--nexus-color-structural-dark-accent)",
    voiceText: "var(--nexus-color-voice-text)",
    voicePrimary: "var(--nexus-color-voice-primary)",
    voiceBorder: "var(--nexus-color-voice-border)",
    voiceSoft: "var(--nexus-color-voice-soft)",
    voiceDark: "var(--nexus-color-voice-dark)",
    tierFast: "var(--nexus-color-tier-fast)",
    tierFastSoft: "var(--nexus-color-tier-fast-soft)",
    tierFastDark: "var(--nexus-color-tier-fast-dark)",
    tierReference: "var(--nexus-color-tier-reference)",
    tierReferenceSoft: "var(--nexus-color-tier-reference-soft)",
    tierReferenceDark: "var(--nexus-color-tier-reference-dark)",
    semanticGreen: "var(--nexus-color-semantic-green)",
    semanticGreenSoft: "var(--nexus-color-semantic-green-soft)",
    semanticGreenDark: "var(--nexus-color-semantic-green-dark)",
    semanticAmber: "var(--nexus-color-semantic-amber)",
    semanticAmberText: "var(--nexus-color-semantic-amber-text)",
    semanticAmberSoft: "var(--nexus-color-semantic-amber-soft)",
    semanticAmberDark: "var(--nexus-color-semantic-amber-dark)",
    semanticRed: "var(--nexus-color-semantic-red)",
    semanticRedSoft: "var(--nexus-color-semantic-red-soft)",
    semanticRedDark: "var(--nexus-color-semantic-red-dark)",
    semanticCaptionGlass: "var(--nexus-color-semantic-caption-glass)",
  },
  design: {
    primary: "var(--nexus-primary)",
    secondary: "var(--nexus-secondary)",
    hover: "var(--nexus-hover)",
    voice: "var(--nexus-voice)",
    voiceBg: "var(--nexus-voice-bg)",
    voiceBorder: "var(--nexus-voice-border)",
    tierFast: "var(--nexus-tier-fast)",
    tierFastBg: "var(--nexus-tier-fast-bg)",
    tierRef: "var(--nexus-tier-ref)",
    tierRefBg: "var(--nexus-tier-ref-bg)",
    canvas: "var(--nexus-canvas)",
    recessed: "var(--nexus-recessed)",
    surface: "var(--nexus-surface)",
    pedestal: "var(--nexus-pedestal)",
    softChip: "var(--nexus-soft-chip)",
    border: "var(--nexus-border)",
    subtle: "var(--nexus-subtle)",
    ink: "var(--nexus-ink)",
    slate: "var(--nexus-slate)",
    muted: "var(--nexus-muted)",
    captionGlass: "var(--nexus-caption-glass)",
    green: "var(--nexus-green)",
    greenBg: "var(--nexus-green-bg)",
    amber: "var(--nexus-amber)",
    amberBg: "var(--nexus-amber-bg)",
    red: "var(--nexus-red)",
    redBg: "var(--nexus-red-bg)",
  },
  semantics: {
    page: "var(--bg-page)",
    surface: "var(--bg-surface)",
    surfaceRecessed: "var(--bg-surface-recessed)",
    surfaceRaised: "var(--bg-surface-raised)",
    surfaceOverlay: "var(--bg-surface-overlay)",
    surfaceGlass: "var(--bg-surface-glass)",
    ink: "var(--text-primary)",
    muted: "var(--text-secondary)",
    mutedSubtle: "var(--text-muted)",
    textInverse: "var(--text-inverse)",
    line: "var(--border-subtle)",
    lineStrong: "var(--border-strong)",
    specularLine: "var(--border-highlight)",
    accent: "var(--accent-primary)",
    accentText: "var(--accent-text)",
    accentSoft: "var(--accent-soft)",
    accentVoice: "var(--accent-voice)",
    warning: "var(--warning)",
    danger: "var(--danger)",
    waveformWave: "var(--waveform-wave)",
    waveformProgress: "var(--waveform-progress)",
    waveformCursor: "var(--waveform-cursor)",
    speaker1: "var(--speaker-1)",
    speaker2: "var(--speaker-2)",
    speaker3: "var(--speaker-3)",
    speaker4: "var(--speaker-4)",
    metricHealthy: "var(--metric-healthy)",
    metricBusy: "var(--metric-busy)",
    metricDanger: "var(--metric-danger)",
  },
  typography: {
    fontSans: "var(--nexus-font-sans)",
    fontMono: "var(--nexus-font-mono)",
    xs: "var(--nexus-text-xs)",
    sm: "var(--nexus-text-sm)",
    base: "var(--nexus-text-base)",
    md: "var(--nexus-text-md)",
    lg: "var(--nexus-text-lg)",
    xl: "var(--nexus-text-xl)",
    xl2: "var(--nexus-text-2xl)",
    hero: "var(--nexus-text-hero)",
  },
  space: {
    s1: "var(--nexus-space-1)",
    s2: "var(--nexus-space-2)",
    s3: "var(--nexus-space-3)",
    s4: "var(--nexus-space-4)",
    s5: "var(--nexus-space-5)",
    s6: "var(--nexus-space-6)",
    s8: "var(--nexus-space-8)",
    s12: "var(--nexus-space-12)",
    s16: "var(--nexus-space-16)",
  },
  radii: {
    xs: "var(--nexus-radius-xs)",
    sm: "var(--nexus-radius-sm)",
    md: "var(--nexus-radius-md)",
    lg: "var(--nexus-radius-lg)",
    xl: "var(--nexus-radius-xl)",
    medium: "var(--radius-medium)",
    large: "var(--radius-large)",
    full: "var(--nexus-radius-full)",
  },
} as const;
