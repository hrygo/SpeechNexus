import { useCallback, useState } from "react";
import { EnterpriseMetricCard } from "@speechnexus/shared";
import {
  AdminReadError,
  type AdminObservabilityApi,
  type ResourcePoolList,
  type WorkspaceUsageSummary,
} from "../api/admin-observability-client";
import { WorkspaceHost } from "../workspaces/WorkspaceHost";

export interface WorkspacesBudgetPageProps {
  api: AdminObservabilityApi;
}

export function WorkspacesBudgetPage({ api }: WorkspacesBudgetPageProps) {
  const [pools, setPools] = useState<ResourcePoolList | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const loadPools = useCallback(async () => {
    setLoading(true);
    setErrorCode(null);
    try {
      setPools(await api.listResourcePools());
    } catch (error) {
      setErrorCode(error instanceof AdminReadError ? error.code : "resource_pool_read_failed");
    } finally {
      setLoading(false);
    }
  }, [api]);

  return (
    <div className="admin-page-stack">
      <section className="admin-panel" aria-label="全平台算力资源池容量">
        <div className="admin-panel-header">
          <div>
            <h2 className="admin-section-title">全平台算力资源池槽位预算</h2>
            <p className="admin-section-subtitle">
              隔离槽位不计入可用容量；所有配额准入在同一关系数据库事务内原子结算。
            </p>
          </div>
          <button
            type="button"
            className="admin-primary-btn"
            disabled={loading}
            onClick={() => void loadPools()}
          >
            {loading ? "读取资源池中…" : "读取资源池容量"}
          </button>
        </div>

        {errorCode ? (
          <div role="alert" className="admin-alert-box">
            资源池读取失败（{errorCode}）。
          </div>
        ) : null}

        {pools && pools.data.length > 0 ? (
          <div className="admin-kpi-grid-3">
            {pools.data.map((pool) => (
              <EnterpriseMetricCard
                key={pool.id}
                title={`${pool.id}（${pool.service_class}）`}
                value={`${pool.active_slots} / ${pool.max_active_slots}`}
                unit="槽位"
                trendText={`节点数 ${pool.node_ids.length} · 实时预留 ${pool.realtime_reserved_slots} · 隔离 ${pool.quarantine_slots}`}
                trendSeverity={pool.quarantine_slots > 0 ? "warning" : "healthy"}
                state="ready"
              />
            ))}
          </div>
        ) : (
          <p className="admin-empty-hint">
            {pools ? "当前无已登记资源池。" : "点击「读取资源池容量」拉取各资源池实时槽位分布。"}
          </p>
        )}
      </section>

      <WorkspaceHost />
    </div>
  );
}

export function WorkspaceUsageInspector({ api }: { api: AdminObservabilityApi }) {
  const [workspaceId, setWorkspaceId] = useState("workspace-default");
  const [usage, setUsage] = useState<WorkspaceUsageSummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const canRead = workspaceId.trim().length >= 2 && !loading;

  const loadUsage = useCallback(async () => {
    const trimmed = workspaceId.trim();
    if (trimmed.length < 2) return;
    setLoading(true);
    setErrorCode(null);
    try {
      setUsage(await api.getWorkspaceUsageSummary(trimmed));
    } catch (error) {
      setUsage(null);
      setErrorCode(error instanceof AdminReadError ? error.code : "workspace_usage_read_failed");
    } finally {
      setLoading(false);
    }
  }, [api, workspaceId]);

  const maxDayJobs = usage
    ? Math.max(
        1,
        ...usage.daily_usage_7d.map((item) => item.asr_jobs + item.tts_jobs + item.voice_jobs),
      )
    : 1;

  return (
    <section className="admin-inspector-section" aria-label="工作区近 7 日用量与配额检查器">
      <h3 className="admin-inspector-heading">工作区配额与近 7 日用量</h3>
      <div className="admin-form-stack">
        <label className="admin-field-label">
          工作区编号
          <input
            type="text"
            className="admin-field-input"
            value={workspaceId}
            onChange={(event) => setWorkspaceId(event.target.value)}
            placeholder="workspace-default"
          />
        </label>
        <button
          type="button"
          className="admin-secondary-btn"
          disabled={!canRead}
          onClick={() => {
            if (!canRead) return;
            void loadUsage();
          }}
        >
          {loading ? "读取用量中…" : "读取工作区 7 日用量"}
        </button>
      </div>

      {errorCode ? (
        <p role="alert" className="admin-alert-box">
          用量读取失败：{errorCode}
        </p>
      ) : null}

      {usage ? (
        <>
          <dl className="admin-kv-list">
            <div className="admin-kv-row">
              <dt>显式配额行</dt>
              <dd>{usage.quota.configured ? "已配置" : "未单独配置"}</dd>
            </div>
            <div className="admin-kv-row">
              <dt>并发上限 / 已占 / 隔离</dt>
              <dd>
                {usage.quota.max_concurrent_attempts} / {usage.quota.held_slots} /{" "}
                {usage.quota.quarantined_slots}
              </dd>
            </div>
            <div className="admin-kv-row">
              <dt>满额策略</dt>
              <dd>
                {usage.quota.overflow_policy === "reject_immediately" ? "满额拒绝" : "退避排队"}
              </dd>
            </div>
          </dl>

          <figure className="admin-chart-figure">
            <svg
              className="admin-chart-svg"
              viewBox="0 0 280 96"
              role="img"
              aria-label="近 7 日语音作业趋势柱图"
            >
              <title>工作区近 7 日 ASR、TTS 与音色作业量</title>
              {usage.daily_usage_7d.map((day, idx) => {
                const total = day.asr_jobs + day.tts_jobs + day.voice_jobs;
                const height = (total / maxDayJobs) * 68;
                const x = 14 + idx * 36;
                const y = 82 - height;
                return (
                  <rect
                    key={day.day}
                    className="admin-chart-bar"
                    x={x}
                    y={y}
                    width={24}
                    height={Math.max(2, height)}
                    rx={2}
                  />
                );
              })}
            </svg>
            <figcaption className="admin-empty-hint">
              UTC 统计周期：{usage.daily_usage_7d[0]?.day} 至{" "}
              {usage.daily_usage_7d[usage.daily_usage_7d.length - 1]?.day}
            </figcaption>
          </figure>
        </>
      ) : null}
    </section>
  );
}
