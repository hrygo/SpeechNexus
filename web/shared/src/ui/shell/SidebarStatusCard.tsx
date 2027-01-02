import type { ReactNode } from "react";

export type SidebarHealthState = "ready" | "degraded" | "unknown";

export interface SidebarStatusCardProps {
  health: SidebarHealthState;
  primaryLabel: string;
  secondaryDetail: string;
  badgeText?: string;
  trailingSlot?: ReactNode;
}

const HEALTH_ARIA: Record<SidebarHealthState, string> = {
  ready: "状态正常",
  degraded: "部分降级或需关注",
  unknown: "状态未知或未连接",
};

/**
 * Shared Component 12: Persistent 2-line sidebar footer status card.
 */
export function SidebarStatusCard({
  health,
  primaryLabel,
  secondaryDetail,
  badgeText,
  trailingSlot,
}: SidebarStatusCardProps) {
  return (
    <div
      className="ws-sidebar-status"
      role="status"
      data-health={health}
      aria-label={`${primaryLabel}：${HEALTH_ARIA[health]}`}
    >
      <div className="ws-sidebar-status-row">
        <span
          className="status-dot ws-sidebar-status-dot"
          data-health={health}
          aria-hidden="true"
        />
        <strong className="ws-sidebar-status-title">{primaryLabel}</strong>
        {badgeText ? <span className="ws-sidebar-status-badge">{badgeText}</span> : null}
      </div>
      <div className="ws-sidebar-status-subrow">
        <span className="ws-sidebar-status-detail">{secondaryDetail}</span>
        {trailingSlot ? <span className="ws-sidebar-status-trailing">{trailingSlot}</span> : null}
      </div>
    </div>
  );
}
