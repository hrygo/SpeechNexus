export type AvailabilityDayStatus = "ok" | "degraded" | "breach" | "missing";

export interface AvailabilityDayBucket {
  date: string;
  status: AvailabilityDayStatus;
  availabilityPct?: number | null;
  requestCount?: number | null;
}

export interface AvailabilityHeatStripProps {
  sloTargetText: string;
  errorBudgetRemainingPct: number | null;
  days: readonly AvailabilityDayBucket[];
}

const STATUS_LABELS: Record<AvailabilityDayStatus, string> = {
  ok: "达标",
  degraded: "波动",
  breach: "超预算",
  missing: "未采样",
};

/**
 * Shared Component 11: Monthly SLO error-budget meter + 30-day availability &
 * traffic heat strip. Unsampled days render explicitly as "missing" (never 100%).
 */
export function AvailabilityHeatStrip({
  sloTargetText,
  errorBudgetRemainingPct,
  days,
}: AvailabilityHeatStripProps) {
  const remainingClamped =
    errorBudgetRemainingPct === null ? 0 : Math.max(0, Math.min(100, errorBudgetRemainingPct));
  const budgetSeverity =
    errorBudgetRemainingPct === null
      ? "missing"
      : remainingClamped <= 20
        ? "critical"
        : remainingClamped <= 50
          ? "warning"
          : "healthy";

  const maxRequests = Math.max(
    1,
    ...days.map((d) =>
      d.requestCount !== null && d.requestCount !== undefined ? d.requestCount : 0,
    ),
  );
  const missingCount = days.filter((d) => d.status === "missing").length;

  return (
    <section className="ws-heat-strip" aria-label="SLO 错误预算与可用性热力带">
      <div className="ws-heat-header">
        <div className="ws-heat-slo-meta">
          <strong>{sloTargetText}</strong>
          <span className="ws-heat-budget-value" data-severity={budgetSeverity}>
            {errorBudgetRemainingPct === null
              ? "错误预算：未采集"
              : `错误预算剩余 ${errorBudgetRemainingPct.toFixed(1)}%`}
          </span>
        </div>
        <div className="ws-heat-legend" aria-hidden="true">
          <span className="ws-heat-legend-item" data-status="ok">
            达标
          </span>
          <span className="ws-heat-legend-item" data-status="degraded">
            波动
          </span>
          <span className="ws-heat-legend-item" data-status="breach">
            超预算
          </span>
          <span className="ws-heat-legend-item" data-status="missing">
            未采样 ({missingCount})
          </span>
        </div>
      </div>

      <div
        className="ws-heat-budget-track"
        role="meter"
        aria-label="月度 SLO 错误预算剩余比例"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={errorBudgetRemainingPct === null ? 0 : Number(remainingClamped.toFixed(1))}
        aria-valuetext={
          errorBudgetRemainingPct === null
            ? "未采集"
            : `剩余 ${errorBudgetRemainingPct.toFixed(1)}%`
        }
      >
        <div
          className="ws-heat-budget-fill"
          data-severity={budgetSeverity}
          style={{ width: `${remainingClamped}%` }}
        />
      </div>

      <ol className="ws-heat-days" aria-label={`最近 ${days.length} 天可用性采样窗口`}>
        {days.map((bucket) => {
          const heightPct =
            bucket.status === "missing"
              ? 36
              : bucket.requestCount !== null && bucket.requestCount !== undefined
                ? Math.max(24, Math.round((bucket.requestCount / maxRequests) * 100))
                : 72;
          const desc =
            bucket.status === "missing"
              ? `${bucket.date}：未采样`
              : `${bucket.date}：${STATUS_LABELS[bucket.status]}${
                  bucket.availabilityPct !== null && bucket.availabilityPct !== undefined
                    ? ` ${bucket.availabilityPct.toFixed(2)}%`
                    : ""
                }`;
          return (
            <li
              key={bucket.date}
              className="ws-heat-day"
              data-status={bucket.status}
              title={desc}
              aria-label={desc}
            >
              <span
                className="ws-heat-day-bar"
                data-status={bucket.status}
                style={{ height: `${heightPct}%` }}
              />
            </li>
          );
        })}
      </ol>
    </section>
  );
}
