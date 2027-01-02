import { useCallback, useEffect, useId, useState, type ReactNode } from "react";
import { STATE_LABELS, type CapabilityState, type NexusTone } from "../../tokens";
import { BrandMark } from "../brand-mark";
import { CommandPalette, type CommandItem } from "./CommandPalette";
import { Kbd } from "./Kbd";
import {
  THEME_LABELS,
  applyThemePreference,
  nextThemePreference,
  type ThemePreference,
} from "./ThemeController";

import "../styles.css";
import "../workstation.css";

export interface WorkstationNavItem {
  id: string;
  label: string;
  group?: string;
  href?: string;
  active?: boolean;
  accent?: "structural" | "voice";
  badge?: string;
  state?: CapabilityState;
  icon?: ReactNode;
  disabled?: boolean;
  onSelect?: () => void;
}

export interface WorkstationSurfaceLink {
  tone: NexusTone;
  label: string;
  href?: string;
  active: boolean;
  onSelect?: () => void;
}

export interface WorkstationShellProps {
  tone: NexusTone;
  brandSubtitle?: string;
  surfaces?: readonly WorkstationSurfaceLink[];
  navItems: readonly WorkstationNavItem[];
  sidebarCollapsed?: boolean;
  onSidebarCollapsedChange?: (collapsed: boolean) => void;
  sidebarStatus?: ReactNode;
  pageTitle: string;
  pageSubtitle?: string;
  headerActions?: ReactNode;
  inspectorTitle?: string;
  inspector?: ReactNode;
  defaultInspectorOpen?: boolean;
  transportDock?: ReactNode;
  commands?: readonly CommandItem[];
  deploymentAlert?: ReactNode;
  boundaryLabel?: string;
  theme?: ThemePreference;
  onThemeChange?: (next: ThemePreference) => void;
  children: ReactNode;
}

/**
 * Unified 3-column Enterprise Workstation AppShell (1440x1024 desktop reference):
 * - 56px top masthead (brand, dual-surface switcher, compliance badges, <search> Ctrl K, Alt I, theme toggle)
 * - 224px left navigation rail (collapsible to 56px icon rail < 1024px) with persistent SidebarStatusCard slot
 * - Natural-flow center stage (#main-content)
 * - 320px collapsible right inspector (overlay drawer < 1280px)
 * - Optional 48px bottom audio transport dock
 *
 * Emits zero business API requests on mount; deployment version checks attach via deploymentAlert.
 */
export function WorkstationShell({
  tone,
  brandSubtitle,
  surfaces,
  navItems,
  sidebarCollapsed,
  onSidebarCollapsedChange,
  sidebarStatus,
  pageTitle,
  pageSubtitle,
  headerActions,
  inspectorTitle = "详情检查器",
  inspector,
  defaultInspectorOpen = true,
  transportDock,
  commands,
  deploymentAlert,
  boundaryLabel = "当前部署共享",
  theme,
  onThemeChange,
  children,
}: WorkstationShellProps) {
  const [uncontrolledCollapsed, setUncontrolledCollapsed] = useState(false);
  const [inspectorOpen, setInspectorOpen] = useState(defaultInspectorOpen);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [uncontrolledTheme, setUncontrolledTheme] = useState<ThemePreference>("light");

  const collapsed = sidebarCollapsed ?? uncontrolledCollapsed;
  const activeTheme = theme ?? uncontrolledTheme;
  const hasInspector = inspector !== undefined && inspector !== null;
  const hasCommands = (commands?.length ?? 0) > 0;
  const inspectorId = useId();
  const pageHeadingId = useId();

  const toggleSidebar = useCallback(() => {
    const next = !collapsed;
    if (onSidebarCollapsedChange) {
      onSidebarCollapsedChange(next);
    } else {
      setUncontrolledCollapsed(next);
    }
  }, [collapsed, onSidebarCollapsedChange]);

  const toggleInspector = useCallback(() => {
    if (!hasInspector) return;
    setInspectorOpen((prev) => !prev);
  }, [hasInspector]);

  const cycleTheme = useCallback(() => {
    const next = nextThemePreference(activeTheme);
    applyThemePreference(next);
    if (onThemeChange) {
      onThemeChange(next);
    } else {
      setUncontrolledTheme(next);
    }
  }, [activeTheme, onThemeChange]);

  useEffect(() => {
    function handleGlobalKey(event: KeyboardEvent) {
      if (event.isComposing) return;
      const key = event.key.toLowerCase();
      if ((event.ctrlKey || event.metaKey) && !event.altKey && key === "k" && hasCommands) {
        event.preventDefault();
        setPaletteOpen((prev) => !prev);
        return;
      }
      if (event.altKey && !event.ctrlKey && !event.metaKey && key === "i" && hasInspector) {
        event.preventDefault();
        setInspectorOpen((prev) => !prev);
      }
    }
    window.addEventListener("keydown", handleGlobalKey);
    return () => window.removeEventListener("keydown", handleGlobalKey);
  }, [hasCommands, hasInspector]);

  const navGroups = new Map<string, WorkstationNavItem[]>();
  for (const item of navItems) {
    const key = item.group ?? "";
    const groupItems = navGroups.get(key) ?? [];
    groupItems.push(item);
    navGroups.set(key, groupItems);
  }

  function handleNavClick(item: WorkstationNavItem) {
    if (item.disabled) return;
    item.onSelect?.();
  }

  return (
    <div
      className="app-shell workstation-shell"
      data-tone={tone}
      data-sidebar-collapsed={collapsed ? "true" : "false"}
      data-inspector-open={hasInspector && inspectorOpen ? "true" : "false"}
    >
      <a className="skip-link" href="#main-content">
        跳到主要内容
      </a>

      <header className="ws-masthead">
        <div className="ws-masthead-left">
          <button
            type="button"
            className="ws-icon-btn"
            aria-label="切换左侧导航栏"
            aria-expanded={!collapsed}
            onClick={toggleSidebar}
          >
            <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
              <path
                d="M2.5 4H13.5M2.5 8H13.5M2.5 12H13.5"
                stroke="currentColor"
                strokeWidth="1.5"
                strokeLinecap="round"
              />
            </svg>
          </button>
          <a className="ws-brand" href="/">
            <BrandMark tone={tone} size={30} decorative />
            <span className="ws-brand-text">
              <strong>SpeechNexus</strong>
              <span className="ws-brand-cn">{brandSubtitle ?? "声枢"}</span>
            </span>
          </a>
        </div>

        {surfaces && surfaces.length > 0 ? (
          <nav className="ws-surface-switcher" aria-label="双端入口切换">
            {surfaces.map((entry) =>
              entry.href && !entry.onSelect ? (
                <a
                  key={entry.tone}
                  href={entry.href}
                  className="ws-surface-pill"
                  data-tone-pill={entry.tone}
                  aria-current={entry.active ? "page" : undefined}
                >
                  {entry.label}
                </a>
              ) : (
                <button
                  key={entry.tone}
                  type="button"
                  className="ws-surface-pill"
                  data-tone-pill={entry.tone}
                  aria-current={entry.active ? "page" : undefined}
                  onClick={() => entry.onSelect?.()}
                >
                  {entry.label}
                </button>
              ),
            )}
          </nav>
        ) : null}

        <div className="ws-masthead-right">
          <span className="ws-boundary-chip" title="部署数据边界">
            {boundaryLabel}
          </span>
          <span className="airgap-badge" title="模型本地离线推理，数据不出部署网络">
            本地离线 · 音频不出网
          </span>

          {hasCommands ? (
            <search className="ws-search-landmark" role="search" aria-label="全局检索">
              <button
                type="button"
                className="ws-search-trigger"
                aria-haspopup="dialog"
                aria-expanded={paletteOpen}
                onClick={() => setPaletteOpen(true)}
              >
                <span>全局检索</span>
                <span aria-hidden="true">
                  <Kbd keys={["Ctrl", "K"]} />
                </span>
              </button>
            </search>
          ) : null}

          {hasInspector ? (
            <button
              type="button"
              className="ws-toolbar-btn"
              aria-expanded={inspectorOpen}
              aria-controls={inspectorId}
              onClick={toggleInspector}
            >
              <span>详情</span>
              <span aria-hidden="true">
                <Kbd keys={["Alt", "I"]} />
              </span>
            </button>
          ) : null}

          <button
            type="button"
            className="ws-toolbar-btn"
            aria-label={`主题：${THEME_LABELS[activeTheme]}，切换界面主题`}
            onClick={cycleTheme}
          >
            <span>主题：{THEME_LABELS[activeTheme]}</span>
          </button>
        </div>
      </header>

      {deploymentAlert ? <div className="ws-alert-slot">{deploymentAlert}</div> : null}

      <div className="ws-body">
        <aside
          className="ws-sidebar"
          aria-label="主功能导航"
          data-collapsed={collapsed ? "true" : "false"}
        >
          <nav className="ws-nav" aria-label="模块导航">
            {Array.from(navGroups.entries()).map(([groupLabel, groupItems]) => (
              <div key={groupLabel || "default"} className="ws-nav-group">
                {groupLabel && !collapsed ? (
                  <div className="ws-nav-group-title">{groupLabel}</div>
                ) : null}
                <ul className="ws-nav-list">
                  {groupItems.map((item) => {
                    const accent = item.accent ?? (tone === "workbench" ? "voice" : "structural");
                    const content = (
                      <>
                        {item.icon ? (
                          <span className="ws-nav-icon" aria-hidden="true">
                            {item.icon}
                          </span>
                        ) : null}
                        {!collapsed ? <span className="ws-nav-label">{item.label}</span> : null}
                        {!collapsed && item.badge ? (
                          <span className="ws-nav-badge" aria-hidden="true">
                            {item.badge}
                          </span>
                        ) : null}
                        {!collapsed && !item.badge && item.state ? (
                          <span className="ws-nav-state" data-state={item.state}>
                            {STATE_LABELS[item.state]}
                          </span>
                        ) : null}
                      </>
                    );

                    return (
                      <li key={item.id}>
                        {item.href && !item.onSelect && !item.disabled ? (
                          <a
                            href={item.href}
                            className="ws-nav-item"
                            data-accent={accent}
                            aria-label={collapsed ? item.label : undefined}
                            aria-current={item.active ? "page" : undefined}
                            title={collapsed ? item.label : undefined}
                          >
                            {content}
                          </a>
                        ) : (
                          <button
                            type="button"
                            className="ws-nav-item"
                            data-accent={accent}
                            aria-label={collapsed ? item.label : undefined}
                            aria-current={item.active ? "page" : undefined}
                            disabled={Boolean(item.disabled)}
                            title={collapsed ? item.label : undefined}
                            onClick={() => handleNavClick(item)}
                          >
                            {content}
                          </button>
                        )}
                      </li>
                    );
                  })}
                </ul>
              </div>
            ))}
          </nav>

          {sidebarStatus ? <div className="ws-sidebar-footer">{sidebarStatus}</div> : null}
        </aside>

        <main id="main-content" className="ws-stage" tabIndex={-1} aria-labelledby={pageHeadingId}>
          <div className="ws-stage-header">
            <div className="ws-stage-titles">
              <h1 id={pageHeadingId} className="ws-stage-title">
                {pageTitle}
              </h1>
              {pageSubtitle ? <p className="ws-stage-subtitle">{pageSubtitle}</p> : null}
            </div>
            {headerActions ? <div className="ws-stage-actions">{headerActions}</div> : null}
          </div>
          <div className="ws-stage-content">{children}</div>
        </main>

        {hasInspector && inspectorOpen ? (
          <aside id={inspectorId} className="ws-inspector" aria-label={inspectorTitle}>
            <div className="ws-inspector-header">
              <h2 className="ws-inspector-title">{inspectorTitle}</h2>
              <button
                type="button"
                className="ws-icon-btn"
                aria-label={`收起${inspectorTitle}`}
                onClick={toggleInspector}
              >
                <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true">
                  <path
                    d="M3.5 3.5L10.5 10.5M10.5 3.5L3.5 10.5"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                  />
                </svg>
              </button>
            </div>
            <div className="ws-inspector-body">{inspector}</div>
          </aside>
        ) : null}
      </div>

      {transportDock ? (
        <div className="ws-transport-dock" role="region" aria-label="音频试听传输坞">
          {transportDock}
        </div>
      ) : null}

      {hasCommands ? (
        <CommandPalette
          open={paletteOpen}
          onClose={() => setPaletteOpen(false)}
          items={commands ?? []}
        />
      ) : null}
    </div>
  );
}
