export { AppShell } from "./ui/app-shell";
export { CapabilityCard } from "./ui/capability-card";
export { BrandMark } from "./ui/brand-mark";
export {
  CONTRACT_IDENTITY_PATH,
  ContractIdentityAlert,
  IDENTITY_TIMEOUT_MS,
} from "./ui/contract-identity";
export { readSse } from "./protocol/sse";

export { WorkstationShell } from "./ui/shell/WorkstationShell";
export { CommandPalette } from "./ui/shell/CommandPalette";
export { DeletionPreflightDrawer } from "./ui/shell/DeletionPreflightDrawer";
export { Kbd } from "./ui/shell/Kbd";
export { SidebarStatusCard } from "./ui/shell/SidebarStatusCard";
export {
  THEME_LABELS,
  applyThemePreference,
  nextThemePreference,
} from "./ui/shell/ThemeController";

export { EnterpriseMetricCard } from "./ui/telemetry/EnterpriseMetricCard";
export { VRAMBudgetGauge } from "./ui/telemetry/VRAMBudgetGauge";
export { AvailabilityHeatStrip } from "./ui/telemetry/AvailabilityHeatStrip";

export { WaveformScrubber } from "./ui/acoustic/WaveformScrubber";
export { LiveVUMeter14 } from "./ui/acoustic/LiveVUMeter14";
export { VoicePersonaAvatar } from "./ui/acoustic/VoicePersonaAvatar";
export { PauseSplitVisualizer } from "./ui/acoustic/PauseSplitVisualizer";

export type { AppShellProps } from "./ui/app-shell";
export type { CapabilityCardProps } from "./ui/capability-card";
export type { BrandMarkProps } from "./ui/brand-mark";

export type {
  WorkstationNavItem,
  WorkstationShellProps,
  WorkstationSurfaceLink,
} from "./ui/shell/WorkstationShell";
export type { CommandItem, CommandPaletteProps } from "./ui/shell/CommandPalette";
export type { DeletionPreflightDrawerProps } from "./ui/shell/DeletionPreflightDrawer";
export type { KbdProps } from "./ui/shell/Kbd";
export type { SidebarHealthState, SidebarStatusCardProps } from "./ui/shell/SidebarStatusCard";
export type { ThemePreference } from "./ui/shell/ThemeController";

export type {
  EnterpriseMetricCardProps,
  MetricTrendSeverity,
} from "./ui/telemetry/EnterpriseMetricCard";
export type { VRAMBudgetGaugeProps } from "./ui/telemetry/VRAMBudgetGauge";
export type {
  AvailabilityDayBucket,
  AvailabilityDayStatus,
  AvailabilityHeatStripProps,
} from "./ui/telemetry/AvailabilityHeatStrip";

export type { WaveformScrubberProps } from "./ui/acoustic/WaveformScrubber";
export type {
  LiveVUFrame,
  LiveVUMeter14Props,
  LiveVUMeterHandle,
} from "./ui/acoustic/LiveVUMeter14";
export type { VoicePersonaAvatarProps } from "./ui/acoustic/VoicePersonaAvatar";
export type {
  PauseSplitSegment,
  PauseSplitVisualizerProps,
} from "./ui/acoustic/PauseSplitVisualizer";

export {
  BRAND_IDENTITY,
  NEXUS_TOKENS,
  TONE_CONFIG,
  STATE_LABELS,
  type BrandIdentity,
  type NexusTone,
  type CapabilityState,
  type ToneConfig,
} from "./tokens";
