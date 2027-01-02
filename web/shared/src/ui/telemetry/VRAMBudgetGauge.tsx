export interface VRAMBudgetGaugeProps {
  label: string;
  observedGb: number | null;
  declaredGb: number;
  budgetGb: number;
  draining?: boolean;
  drainNote?: string;
}

function clampRatio(value: number, total: number): number {
  if (!Number.isFinite(value) || !Number.isFinite(total) || total <= 0) return 0;
  return Math.max(0, Math.min(1, value / total));
}

function resolveUtilizationVar(ratio: number): string {
  if (ratio >= 0.9) return "var(--metric-danger)";
  if (ratio >= 0.75) return "var(--metric-busy)";
  return "var(--metric-healthy)";
}

/**
 * Shared Component 02: SVG circular VRAM ring gauge + observed/declared/budget
 * 3-tier scale. Honestly displays "未采集" when observedGb is null.
 */
export function VRAMBudgetGauge({
  label,
  observedGb,
  declaredGb,
  budgetGb,
  draining = false,
  drainNote,
}: VRAMBudgetGaugeProps) {
  const radius = 34;
  const circumference = 2 * Math.PI * radius;
  const declaredRatio = clampRatio(declaredGb, budgetGb);
  const activeValue = observedGb ?? declaredGb;
  const activeRatio = clampRatio(activeValue, budgetGb);
  const pct = Math.round(activeRatio * 100);
  const ringStrokeVar = resolveUtilizationVar(activeRatio);

  const observedText = observedGb === null ? "未采集" : `${observedGb.toFixed(1)} GB`;
  const declaredText = `${declaredGb.toFixed(1)} GB`;
  const budgetText = `${budgetGb.toFixed(1)} GB`;

  return (
    <div
      className="ws-vram-gauge"
      role="meter"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={budgetGb}
      aria-valuenow={Number(activeValue.toFixed(1))}
      aria-valuetext={`${label}：实测 ${observedText}，声明 ${declaredText}，预算 ${budgetText}（${pct}%）`}
      data-draining={draining ? "true" : undefined}
    >
      <div className="ws-vram-ring-wrap">
        <svg viewBox="0 0 88 88" width="80" height="80" aria-hidden="true">
          <circle cx="44" cy="44" r={radius} fill="none" stroke="var(--line)" strokeWidth="7" />
          <circle
            cx="44"
            cy="44"
            r={radius}
            fill="none"
            stroke="var(--accent-soft)"
            strokeWidth="7"
            strokeDasharray={`${(declaredRatio * circumference).toFixed(2)} ${circumference.toFixed(2)}`}
            strokeLinecap="round"
            transform="rotate(-90 44 44)"
          />
          <circle
            cx="44"
            cy="44"
            r={radius}
            fill="none"
            stroke={ringStrokeVar}
            strokeWidth="7"
            strokeDasharray={`${(activeRatio * circumference).toFixed(2)} ${circumference.toFixed(2)}`}
            strokeLinecap="round"
            transform="rotate(-90 44 44)"
          />
        </svg>
        <div className="ws-vram-center">
          <strong>{pct}%</strong>
          <span>{observedGb === null ? "声明" : "实测"}</span>
        </div>
      </div>

      <div className="ws-vram-details">
        <div className="ws-vram-title-row">
          <strong className="ws-vram-label">{label}</strong>
          {draining ? <span className="ws-vram-drain-badge">平滑排水中</span> : null}
        </div>
        <dl className="ws-vram-scale">
          <div>
            <dt>实测</dt>
            <dd data-unobserved={observedGb === null ? "true" : undefined}>{observedText}</dd>
          </div>
          <div>
            <dt>声明</dt>
            <dd>{declaredText}</dd>
          </div>
          <div>
            <dt>预算</dt>
            <dd>{budgetText}</dd>
          </div>
        </dl>
        {drainNote ? <p className="ws-vram-note">{drainNote}</p> : null}
      </div>
    </div>
  );
}
