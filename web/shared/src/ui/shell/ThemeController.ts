export type ThemePreference = "light" | "dark" | "system";

export const THEME_LABELS: Record<ThemePreference, string> = {
  light: "浅色",
  dark: "深色",
  system: "跟随系统",
} as const;

export function nextThemePreference(current: ThemePreference): ThemePreference {
  if (current === "light") return "dark";
  if (current === "dark") return "system";
  return "light";
}

/**
 * Synchronizes explicit light/dark/system theme choice to the document root and
 * updates any non-media theme-color meta element using the active --page token.
 */
export function applyThemePreference(
  preference: ThemePreference,
  doc: Document = document,
): ThemePreference {
  const root = doc.documentElement;
  if (preference === "system") {
    delete root.dataset.theme;
  } else {
    root.dataset.theme = preference;
  }

  const meta = doc.querySelector<HTMLMetaElement>('meta[name="theme-color"]:not([media])');
  if (meta && typeof window !== "undefined") {
    const resolvedPage = window.getComputedStyle(root).getPropertyValue("--page").trim();
    if (resolvedPage) {
      meta.setAttribute("content", resolvedPage);
    }
  }

  return preference;
}
