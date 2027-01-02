import { useCallback, useState } from "react";
import { EnterpriseMetricCard, VRAMBudgetGauge } from "@speechnexus/shared";
import {
  AdminReadError,
  type AdminObservabilityApi,
  type ClusterTopologySnapshot,
} from "../api/admin-observability-client";
import { ClusterTopologyDiagram } from "../components/ClusterTopologyDiagram";
import { DiagnosticsHost } from "../diagnostics/DiagnosticsHost";

export interface OverviewTopologyPageProps {
  api: AdminObservabilityApi;
  onTopologyLoaded?: (snapshot: ClusterTopologySnapshot) => void;
}

export function OverviewTopologyPage({ api, onTopologyLoaded }: OverviewTopologyPageProps) {
  const [snapshot, setSnapshot] = useState<ClusterTopologySnapshot | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const loadTopology = useCallback(async () => {
    setLoading(true);
    setErrorCode(null);
    try {
      const next = await api.getTopology();
      setSnapshot(next);
      onTopologyLoaded?.(next);
    } catch (error) {
      setErrorCode(error instanceof AdminReadError ? error.code : "admin_topology_read_failed");
    } finally {
      setLoading(false);
    }
  }, [api, onTopologyLoaded]);

  const readyNodes = snapshot
    ? snapshot.nodes.filter((node) => node.node_state === "ready").length
    : 0;
  const activeSlots = snapshot
    ? snapshot.nodes.reduce((sum, node) => sum + node.active_slots, 0)
    : 0;
  const maxSlots = snapshot
    ? snapshot.nodes.reduce((sum, node) => sum + node.max_active_slots, 0)
    : 0;

  return (
    <div className="admin-page-stack">
      <div className="admin-action-bar">
        <div>
          <h2 className="admin-section-title">集群拓扑与节点算力总览</h2>
          <p className="admin-section-subtitle">
            {snapshot
              ? `快照时间：${snapshot.generated_at} · 硬件传感器未接入时仅展示声明预算`
              : "首屏不自动发起业务读取；点击右侧按钮按权威读源核对集群拓扑与显存预算。"}
          </p>
        </div>
        <div className="admin-action-group">
          <button
            type="button"
            className="admin-primary-btn"
            disabled={loading}
            onClick={() => void loadTopology()}
          >
            {loading ? "读取拓扑中…" : "读取集群拓扑快照"}
          </button>
        </div>
      </div>

      {errorCode ? (
        <div role="alert" className="admin-alert-box">
          拓扑快照读取失败（{errorCode}）；既有视图未自动伪造替代数据。
        </div>
      ) : null}

      <section className="admin-kpi-grid" aria-label="集群运行关键指标">
        <EnterpriseMetricCard
          title="就绪计算节点"
          value={snapshot ? `${readyNodes} / ${snapshot.nodes.length}` : null}
          emptyText="等待读取拓扑快照"
          trendText="来自 host_nodes 权威读源"
          state={snapshot ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="活跃并发槽位"
          value={snapshot ? `${activeSlots} / ${maxSlots}` : null}
          emptyText="等待读取拓扑快照"
          trendText="来自 engine_instances 实时槽位账本"
          state={snapshot ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="活跃资源池"
          value={snapshot ? String(snapshot.storage_witness.active_resource_pools) : null}
          emptyText="等待读取拓扑快照"
          trendText="resource_pools 活跃池计数"
          state={snapshot ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="待对账隔离租约"
          value={snapshot ? String(snapshot.storage_witness.quarantined_leases) : null}
          emptyText="等待读取拓扑快照"
          trendText="发现隔离租约需进入「任务队列与恢复」核验停止证据"
          state={snapshot ? "ready" : "contract"}
          trendSeverity={
            snapshot && snapshot.storage_witness.quarantined_leases > 0 ? "warning" : "neutral"
          }
        />
      </section>

      <ClusterTopologyDiagram zones={snapshot?.zones ?? null} loading={loading} />

      <section className="admin-panel" aria-label="计算节点显存预算与运行态">
        <div className="admin-panel-header">
          <div>
            <h2 className="admin-section-title">计算节点显存与并发水位</h2>
            <p className="admin-section-subtitle">
              显存环表严格区分声明显存预算与控制器硬件实测；未采集硬件探针时保持「未采集」。
            </p>
          </div>
          <span className="admin-chip-neutral">
            {snapshot ? `${snapshot.nodes.length} 个登记节点` : "尚未读取"}
          </span>
        </div>

        {snapshot && snapshot.nodes.length > 0 ? (
          <div className="admin-gauge-grid">
            {snapshot.nodes.map((node) => (
              <div key={node.node_id} className="admin-page-stack">
                <VRAMBudgetGauge
                  label={`${node.node_id}（${node.memory_architecture}）`}
                  budgetGb={Math.max(0.1, node.allocatable_vram_mb / 1024)}
                  declaredGb={(node.claimed_vram_mb + node.quarantined_vram_mb) / 1024}
                  observedGb={node.observed_vram_mb === null ? null : node.observed_vram_mb / 1024}
                  draining={node.draining_instances > 0}
                  {...(node.draining_instances > 0
                    ? { drainNote: `排空中实例 ${node.draining_instances} 个` }
                    : {})}
                />
                <p className="admin-section-subtitle">
                  {node.telemetry_source === "declared_only"
                    ? `仅声明预算 · 就绪实例 ${node.ready_instances} · 槽位 ${node.active_slots}/${node.max_active_slots}`
                    : `控制器实测 · 温度 ${node.gpu_temp_celsius ?? "—"}°C`}
                </p>
              </div>
            ))}
          </div>
        ) : (
          <p className="admin-empty-hint">
            {snapshot
              ? "当前部署尚未登记计算节点（host_nodes 为空）。"
              : "点击「读取集群拓扑快照」查看各计算节点显存预算与活跃实例分布。"}
          </p>
        )}
      </section>

      <DiagnosticsHost />
    </div>
  );
}

export function OverviewInspector({ snapshot }: { snapshot: ClusterTopologySnapshot | null }) {
  return (
    <>
      <section className="admin-inspector-section" aria-label="存储见证快照">
        <h3 className="admin-inspector-heading">权威存储见证</h3>
        <dl className="admin-kv-list">
          <div className="admin-kv-row">
            <dt>关系数据库见证</dt>
            <dd>{snapshot ? snapshot.storage_witness.database_status : "未读取"}</dd>
          </div>
          <div className="admin-kv-row">
            <dt>对象存储见证</dt>
            <dd>{snapshot ? snapshot.storage_witness.object_storage_status : "未读取"}</dd>
          </div>
          <div className="admin-kv-row">
            <dt>活跃资源池</dt>
            <dd>{snapshot ? snapshot.storage_witness.active_resource_pools : "—"}</dd>
          </div>
          <div className="admin-kv-row">
            <dt>隔离租约数</dt>
            <dd>{snapshot ? snapshot.storage_witness.quarantined_leases : "—"}</dd>
          </div>
        </dl>
      </section>

      <section className="admin-inspector-section" aria-label="部署网络与数据边界说明">
        <h3 className="admin-inspector-heading">企业部署边界</h3>
        <p className="admin-empty-hint">
          首期没有登录与角色隔离。AdminUI 与工作台在同一部署内共享数据，管理 API
          仍须由部署网络与入口网关限制访问；音频、转写与声纹特征严禁离开部署网络。
        </p>
      </section>
    </>
  );
}
