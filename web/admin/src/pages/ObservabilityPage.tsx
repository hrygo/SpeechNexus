import { useCallback, useState } from "react";
import { AvailabilityHeatStrip, EnterpriseMetricCard } from "@speechnexus/shared";
import {
  AdminReadError,
  type AdminObservabilityApi,
  type AuditEventList,
  type ObservabilitySummary,
  type ObservabilityTimeseries,
  type ObservabilityWindow,
} from "../api/admin-observability-client";

export interface ObservabilityPageProps {
  api: AdminObservabilityApi;
}

const WINDOWS: readonly ObservabilityWindow[] = ["1h", "24h", "7d", "30d"];

const PIPELINE_LABELS: Record<string, string> = {
  sync_asr: "同步语音转写（Sync ASR）",
  async_file_asr: "异步文件转写（Async File ASR）",
  sync_tts: "同步语音合成（Sync TTS）",
  voice_craft: "音色设计与克隆（Voice Craft）",
  realtime_stream: "实时双工字幕流（Realtime）",
};

function formatPercent(ratio: number | null): string {
  if (ratio === null) return "无采样";
  return `${(ratio * 100).toFixed(2)}%`;
}

function formatMs(ms: number | null): string {
  return ms === null ? "—" : `${ms} ms`;
}

export function ObservabilityPage({ api }: ObservabilityPageProps) {
  const [windowKey, setWindowKey] = useState<ObservabilityWindow>("24h");
  const [summary, setSummary] = useState<ObservabilitySummary | null>(null);
  const [series, setSeries] = useState<ObservabilityTimeseries | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const loadObservability = useCallback(
    async (targetWindow: ObservabilityWindow) => {
      setLoading(true);
      setErrorCode(null);
      try {
        const [nextSummary, nextSeries] = await Promise.all([
          api.getObservabilitySummary(targetWindow),
          api.getObservabilityTimeseries(targetWindow),
        ]);
        setSummary(nextSummary);
        setSeries(nextSeries);
      } catch (error) {
        setErrorCode(
          error instanceof AdminReadError ? error.code : "admin_observability_read_failed",
        );
      } finally {
        setLoading(false);
      }
    },
    [api],
  );

  const points = series?.points ?? [];
  const maxReq = Math.max(1, ...points.map((pt) => pt.total_requests));
  const maxLatency = Math.max(1, ...points.map((pt) => pt.p95_ms ?? pt.p50_ms ?? 0));

  const p50Path = points
    .map((pt, idx) => {
      if (pt.p50_ms === null) return null;
      const x = points.length <= 1 ? 300 : 28 + (idx / (points.length - 1)) * 544;
      const y = 136 - (pt.p50_ms / maxLatency) * 108;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .filter((item): item is string => item !== null)
    .join(" ");

  const p95Path = points
    .map((pt, idx) => {
      if (pt.p95_ms === null) return null;
      const x = points.length <= 1 ? 300 : 28 + (idx / (points.length - 1)) * 544;
      const y = 136 - (pt.p95_ms / maxLatency) * 108;
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .filter((item): item is string => item !== null)
    .join(" ");

  return (
    <div className="admin-page-stack">
      <div className="admin-action-bar">
        <div className="admin-action-group" role="group" aria-label="可观测统计时间窗">
          {WINDOWS.map((option) => (
            <button
              key={option}
              type="button"
              className="admin-pill-btn"
              aria-pressed={windowKey === option}
              onClick={() => setWindowKey(option)}
            >
              {option}
            </button>
          ))}
        </div>
        <button
          type="button"
          className="admin-primary-btn"
          disabled={loading}
          onClick={() => void loadObservability(windowKey)}
        >
          {loading ? "读取监控中…" : `读取 ${windowKey} 监控与 SLO 快照`}
        </button>
      </div>

      {errorCode ? (
        <div role="alert" className="admin-alert-box">
          监控快照读取失败（{errorCode}）；探活过滤读源未返回有效聚合桶。
        </div>
      ) : null}

      <section className="admin-kpi-grid-3" aria-label="六项核心黄金信号">
        <EnterpriseMetricCard
          title="当前活跃并发槽位"
          value={
            summary
              ? `${summary.golden_signals.active_concurrency_slots.current} / ${summary.golden_signals.active_concurrency_slots.capacity}`
              : null
          }
          emptyText="待读取"
          trendText="来自受管推理实例槽位账本"
          state={summary ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="真实业务 QPM"
          value={
            summary
              ? summary.golden_signals.business_qpm === null
                ? "无采样"
                : summary.golden_signals.business_qpm.toFixed(2)
              : null
          }
          emptyText="待读取"
          trendText="已硬过滤 /healthz、/readyz、/version 与管理探针"
          state={summary ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="ASR RTF（P50 / P95）"
          value={
            summary
              ? summary.golden_signals.asr_rtf.p50 === null
                ? "无采样"
                : `${summary.golden_signals.asr_rtf.p50} / ${summary.golden_signals.asr_rtf.p95 ?? "—"}`
              : null
          }
          emptyText="待读取"
          trendText="转写实时率（越低越快）"
          state={summary ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="TTS 首包 TTFT（P50 / P95）"
          value={
            summary
              ? summary.golden_signals.tts_ttft_ms.p50 === null
                ? "无采样"
                : `${summary.golden_signals.tts_ttft_ms.p50} / ${summary.golden_signals.tts_ttft_ms.p95 ?? "—"} ms`
              : null
          }
          emptyText="待读取"
          trendText="合成首包到达延迟"
          state={summary ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="真实业务成功率"
          value={summary ? formatPercent(summary.golden_signals.business_success_rate) : null}
          emptyText="待读取"
          trendText="无业务请求窗口诚实标注「无采样」"
          state={summary ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="自动重试与自愈计数"
          value={summary ? String(summary.golden_signals.retried_or_healed_count) : null}
          emptyText="待读取"
          trendText={`统计窗口：${summary ? summary.window : windowKey}`}
          state={summary ? "ready" : "contract"}
        />
      </section>

      <section className="admin-panel" aria-label="业务流量与分位延迟趋势">
        <div className="admin-panel-header">
          <div>
            <h2 className="admin-section-title">统一时间轴业务请求量与 P50/P95 延迟</h2>
            <p className="admin-section-subtitle">
              {series
                ? `步长 ${series.step_seconds}s · 共 ${points.length} 个观测桶`
                : "点击上方读取按钮拉取低基数 PostgreSQL 分钟聚合序列。"}
            </p>
          </div>
          <span className="admin-chip-neutral">{series ? `${points.length} 点` : "等待读取"}</span>
        </div>

        {points.length > 0 ? (
          <figure className="admin-chart-figure">
            <svg
              className="admin-chart-svg"
              viewBox="0 0 600 160"
              role="img"
              aria-label="业务流量与 P50/P95 延迟时间序列图"
            >
              <title>业务流量柱状与 P50/P95 分位延迟折线图</title>
              {points.map((pt, idx) => {
                const slotWidth = 544 / Math.max(1, points.length);
                const barWidth = Math.max(4, Math.min(24, slotWidth * 0.6));
                const x = 28 + idx * slotWidth + (slotWidth - barWidth) / 2;
                const height = (pt.total_requests / maxReq) * 108;
                const y = 136 - height;
                return (
                  <rect
                    key={pt.timestamp}
                    className="admin-chart-bar"
                    x={x}
                    y={y}
                    width={barWidth}
                    height={Math.max(2, height)}
                    rx={2}
                  />
                );
              })}
              {p50Path ? <polyline className="admin-chart-line-p50" points={p50Path} /> : null}
              {p95Path ? <polyline className="admin-chart-line-p95" points={p95Path} /> : null}
            </svg>
            <figcaption className="admin-empty-hint">
              柱高表示每桶真实业务请求数（峰值 {maxReq}），实线为 P50 延迟、虚线为 P95 延迟（峰值{" "}
              {maxLatency} ms）。
            </figcaption>
          </figure>
        ) : (
          <p className="admin-empty-hint">
            {series
              ? "当前所选时间窗内暂无真实业务采样桶（探活请求已过滤）。"
              : "尚未读取时间序列数据。"}
          </p>
        )}
      </section>

      <section className="admin-panel" aria-label="五条语音流水线分位延迟矩阵">
        <div className="admin-panel-header">
          <h2 className="admin-section-title">流水线分位延迟矩阵（P50 / P95 / P99）</h2>
          <span className="admin-chip-neutral">12 档直方图单调插值</span>
        </div>
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">业务流水线</th>
                <th scope="col">总请求</th>
                <th scope="col">成功</th>
                <th scope="col">失败</th>
                <th scope="col">P50</th>
                <th scope="col">P95</th>
                <th scope="col">P99</th>
              </tr>
            </thead>
            <tbody>
              {(summary?.pipeline_latencies ?? []).length > 0 ? (
                summary!.pipeline_latencies.map((row) => (
                  <tr key={row.pipeline_kind}>
                    <td>{PIPELINE_LABELS[row.pipeline_kind] ?? row.pipeline_kind}</td>
                    <td>{row.total_requests}</td>
                    <td>{row.succeeded_requests}</td>
                    <td>{row.failed_requests}</td>
                    <td>{formatMs(row.p50_ms)}</td>
                    <td>{formatMs(row.p95_ms)}</td>
                    <td>{formatMs(row.p99_ms)}</td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={7}>尚未读取分位矩阵，请点击「读取监控与 SLO 快照」。</td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <AvailabilityHeatStrip
        sloTargetText={`月度 SLO 目标 ${(summary ? summary.slo_budget.target_ratio * 100 : 99.5).toFixed(2)}%`}
        errorBudgetRemainingPct={
          summary && summary.slo_budget.remaining_budget_ratio !== null
            ? summary.slo_budget.remaining_budget_ratio * 100
            : null
        }
        days={
          summary
            ? summary.slo_budget.daily_windows.map((item) => ({
                date: item.day,
                status: item.status,
                availabilityPct:
                  item.availability_ratio === null ? null : item.availability_ratio * 100,
                requestCount: item.total_requests,
              }))
            : []
        }
      />
    </div>
  );
}

export function ObservabilityAuditInspector({ api }: { api: AdminObservabilityApi }) {
  const [events, setEvents] = useState<AuditEventList | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const loadAudit = useCallback(async () => {
    setLoading(true);
    setErrorCode(null);
    try {
      setEvents(await api.listAuditEvents());
    } catch (error) {
      setErrorCode(error instanceof AdminReadError ? error.code : "audit_read_failed");
    } finally {
      setLoading(false);
    }
  }, [api]);

  return (
    <section className="admin-inspector-section" aria-label="绑定生命周期审计事件流">
      <h3 className="admin-inspector-heading">生命周期审计流</h3>
      <p className="admin-empty-hint">只读读取不可变模型绑定审计事件（不含敏感内容或私密凭据）。</p>
      <button
        type="button"
        className="admin-secondary-btn"
        disabled={loading}
        onClick={() => void loadAudit()}
      >
        {loading ? "读取审计中…" : "读取绑定审计事件"}
      </button>
      {errorCode ? (
        <p role="alert" className="admin-alert-box">
          审计读取失败：{errorCode}
        </p>
      ) : null}
      {events ? (
        events.data.length > 0 ? (
          <ul className="admin-audit-list">
            {events.data.map((item) => (
              <li key={item.id} className="admin-audit-item">
                <div className="admin-audit-meta">
                  <strong>{item.action}</strong>
                  <span>{item.occurred_at}</span>
                </div>
                <div>
                  <code>{item.resource_id}</code> · {item.resource_type}
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <p className="admin-empty-hint">当前无已记录的绑定审计事件。</p>
        )
      ) : null}
    </section>
  );
}
