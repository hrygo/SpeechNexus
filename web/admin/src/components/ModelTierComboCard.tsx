import type { ModelTierCombo } from "../api/admin-observability-client";

export interface ModelTierComboCardProps {
  combo: ModelTierCombo;
  selected?: boolean;
  onInspect?: (tier: ModelTierCombo["tier"]) => void;
}

const TIER_META: Record<ModelTierCombo["tier"], { title: string; summary: string }> = {
  fast: {
    title: "极速档 · Fast",
    summary: "优先吞吐与低首包延迟，适合高频实时字幕与批量转写。",
  },
  quality: {
    title: "品质档 · Quality",
    summary: "均衡准确度、韵律自然度与显存预算，推荐生产默认档位。",
  },
  reference: {
    title: "参考档 · Reference",
    summary: "高精度参考模型组合，适用于关键校对与高保真音色验证。",
  },
};

const STATUS_TEXT: Record<ModelTierCombo["status"], string> = {
  active: "运行中",
  standby: "已发布待命",
  unqualified: "未获资格",
};

/**
 * Admin Component 06: ModelTierComboCard (fast / quality / reference).
 * Enforces two-layer disabled guard on inspection/activation when unqualified.
 */
export function ModelTierComboCard({
  combo,
  selected = false,
  onInspect,
}: ModelTierComboCardProps) {
  const meta = TIER_META[combo.tier];
  const disabled = !combo.qualified;

  function handleInspect() {
    if (disabled) return;
    onInspect?.(combo.tier);
  }

  return (
    <article
      className="admin-tier-card"
      data-tier={combo.tier}
      data-tier-status={combo.status}
      data-selected={selected ? "true" : "false"}
      aria-label={meta.title}
    >
      <div className="admin-tier-card-head">
        <div>
          <h3 className="admin-tier-title">{meta.title}</h3>
          <p className="admin-tier-summary">{meta.summary}</p>
        </div>
        <span className="admin-tier-badge" data-tier-status={combo.status}>
          {STATUS_TEXT[combo.status]}
        </span>
      </div>

      <dl className="admin-tier-metrics">
        <div>
          <dt>活跃实例</dt>
          <dd>{combo.active_instances}</dd>
        </div>
        <div>
          <dt>并发槽位</dt>
          <dd>
            {combo.active_slots} / {combo.max_active_slots}
          </dd>
        </div>
        <div>
          <dt>声明显存</dt>
          <dd>{combo.declared_vram_mb} MiB</dd>
        </div>
      </dl>

      <div className="admin-tier-bindings">
        <span className="admin-tier-bindings-label">已绑定模型版本</span>
        {combo.binding_ids.length > 0 ? (
          <ul className="admin-tier-binding-list">
            {combo.binding_ids.map((id) => (
              <li key={id}>
                <code>{id}</code>
              </li>
            ))}
          </ul>
        ) : (
          <p className="admin-empty-hint">当前档位暂无已发布绑定</p>
        )}
      </div>

      <div className="admin-tier-actions">
        <button
          type="button"
          className="admin-secondary-btn"
          disabled={disabled}
          aria-pressed={selected}
          onClick={handleInspect}
        >
          {disabled ? "需先完成资格报告" : selected ? "正在检视该档位" : "检视档位明细"}
        </button>
      </div>
    </article>
  );
}
