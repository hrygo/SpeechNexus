import { useEffect, useId, type ReactNode } from "react";

export interface DeletionPreflightDrawerProps {
  open: boolean;
  title?: string;
  targetSummary?: string;
  onClose: () => void;
  children: ReactNode;
}

/**
 * Reusable non-blocking deletion preflight & recovery drawer hosted inside the
 * right-hand inspector of Overview (09) and Shared Voices (14), replacing the
 * retired standalone deletions primary route while keeping version/digest
 * preflight confirmation semantics intact.
 */
export function DeletionPreflightDrawer({
  open,
  title = "安全删除预检与恢复抽屉",
  targetSummary,
  onClose,
  children,
}: DeletionPreflightDrawerProps) {
  const titleId = useId();

  useEffect(() => {
    if (!open) return;
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === "Escape") {
        onClose();
      }
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [open, onClose]);

  return (
    <section
      className="ws-preflight-drawer"
      aria-labelledby={titleId}
      data-testid="deletion-preflight-drawer"
      hidden={!open}
    >
      <div className="ws-preflight-drawer-header">
        <div className="ws-preflight-drawer-heading-group">
          <h3 id={titleId} className="ws-preflight-drawer-title">
            {title}
          </h3>
          {targetSummary ? <p className="ws-preflight-drawer-summary">{targetSummary}</p> : null}
        </div>
        <button
          type="button"
          className="ws-icon-btn"
          aria-label="收起删除预检抽屉"
          onClick={onClose}
        >
          <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true">
            <path
              d="M3 3l8 8M11 3l-8 8"
              stroke="currentColor"
              strokeWidth="1.5"
              strokeLinecap="round"
            />
          </svg>
        </button>
      </div>
      <div className="ws-preflight-drawer-body">{children}</div>
    </section>
  );
}
