import { useId } from "react";
import { STATE_LABELS, type CapabilityState } from "../../tokens";

export type MetricTrendSeverity = "healthy" | "warning" | "critical" | "neutral";

export interface EnterpriseMetricCardProps {
  title: string;
  value?: string | number | null;
  unit?: string;
  trendText?: string;
  trendSeverity?: MetricTrendSeverity;
  series?: readonly number[];
  chartKind?: "area" | "bar";
  sloThreshold?: number;
  sloNote?: string;
  state?: CapabilityState;
  emptyText?: string;
  accent?: "structural" | "voice";
}

function buildSparklineGeometry(series: readonly number[], sloThreshold?: number) {
  const width = 120;
  const height = 32;
  const padY = 3;
  const finite = series.filter((v) => Number.isFinite(v));
  const candidates =
    sloThreshold !== undefined && Number.isFinite(sloThreshold)
      ? [...finite, sloThreshold]
      : finite;
  const min = Math.min(...candidates);
  const max = Math.max(...candidates);
  const span = max - min || 1;
  const toY = (v: number) => height - padY - ((v - min) / span) * (height - padY * 2);

  const stepX = series.length > 1 ? width / (series.length - 1) : width;
  const points = series.map((v, idx) => ({
    x: Number((idx * stepX).toFixed(2)),
    y: Number(toY(Number.isFinite(v) ? v : min).toFixed(2)),
  }));

  const linePath = points.map((pt, idx) => `${idx === 0 ? "M" : "L"}${pt.x} ${pt.y}`).join(" ");
  const areaPath = `${linePath} L${width} ${height} L0 ${height} Z`;
  const thresholdY =
    sloThreshold !== undefined && Number.isFinite(sloThreshold)
      ? Number(toY(sloThreshold).toFixed(2))
      : null;

  return { width, height, points, linePath, areaPath, thresholdY };
}

/**
 * Shared Component 01: High-density Enterprise KPI card with inline SVG sparkline,
 * optional SLO threshold line, and honest contract/planned empty state.
 */
export function EnterpriseMetricCard({
  title,
  value,
  unit,
  trendText,
  trendSeverity = "neutral",
  series,
  chartKind = "area",
  sloThreshold,
  sloNote,
  state,
  emptyText = "暂无可读遥测",
  accent = "structural",
}: EnterpriseMetricCardProps) {
  const gradId = `ws-metric-grad-${useId().replace(/:/g, "")}`;
  const isUnavailable = value === undefined || value === null || state === "planned";
  const hasSeries = !isUnavailable && series !== undefined && series.length >= 2;
  const strokeVar = accent === "voice" ? "var(--nexus-voice)" : "var(--nexus-secondary)";

  const geometry = hasSeries ? buildSparklineGeometry(series, sloThreshold) : null;

  return (
    <article
      className="ws-metric-card"
      data-accent={accent}
      data-state={state ?? (isUnavailable ? "contract" : "ready")}
      aria-label={title}
    >
      <div className="ws-metric-header">
        <span className="ws-metric-title">{title}</span>
        {trendText && !isUnavailable ? (
          <span className="ws-metric-trend" data-severity={trendSeverity}>
            {trendText}
          </span>
        ) : state && state !== "ready" ? (
          <span className="ws-metric-state" data-state={state}>
            {STATE_LABELS[state]}
          </span>
        ) : null}
      </div>

      {isUnavailable ? (
        <div className="ws-metric-empty" role="status">
          <span className="ws-metric-empty-dash">—</span>
          <span className="ws-metric-empty-text">{emptyText}</span>
        </div>
      ) : (
        <div className="ws-metric-value-row">
          <strong className="ws-metric-value">{value}</strong>
          {unit ? <span className="ws-metric-unit">{unit}</span> : null}
        </div>
      )}

      {geometry ? (
        <svg
          className="ws-metric-spark"
          viewBox={`0 0 ${geometry.width} ${geometry.height}`}
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          <defs>
            <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor={strokeVar} stopOpacity="0.24" />
              <stop offset="100%" stopColor={strokeVar} stopOpacity="0.02" />
            </linearGradient>
          </defs>
          {geometry.thresholdY !== null ? (
            <line
              x1="0"
              y1={geometry.thresholdY}
              x2={geometry.width}
              y2={geometry.thresholdY}
              stroke="var(--metric-busy)"
              strokeWidth="1"
              strokeDasharray="3 2"
            />
          ) : null}
          {chartKind === "bar" ? (
            geometry.points.map((pt, idx) => {
              const barWidth = Math.max(2, geometry.width / geometry.points.length - 2);
              const barX = (idx * geometry.width) / geometry.points.length + 1;
              const barH = Math.max(2, geometry.height - pt.y);
              return (
                <rect
                  key={idx}
                  x={barX}
                  y={pt.y}
                  width={barWidth}
                  height={barH}
                  rx="1"
                  fill={strokeVar}
                />
              );
            })
          ) : (
            <>
              <path d={geometry.areaPath} fill={`url(#${gradId})`} />
              <path
                d={geometry.linePath}
                fill="none"
                stroke={strokeVar}
                strokeWidth="1.75"
                strokeLinecap="round"
                strokeLinejoin="round"
              />
            </>
          )}
        </svg>
      ) : (
        <div className="ws-metric-baseline" aria-hidden="true" />
      )}

      {sloNote ? <p className="ws-metric-slo">{sloNote}</p> : null}
    </article>
  );
}
