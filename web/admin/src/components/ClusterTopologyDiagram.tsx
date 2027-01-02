import type { TopologyZoneSummary } from "../api/admin-observability-client";

export interface ClusterTopologyDiagramProps {
  zones: readonly TopologyZoneSummary[] | null;
  loading?: boolean;
}

const DEFAULT_ZONES: readonly TopologyZoneSummary[] = [
  {
    zone_id: "edge_ingress",
    label: "接入网关",
    status: "unobserved",
    active_units: 0,
    total_units: 0,
    detail: "等待读取拓扑快照",
  },
  {
    zone_id: "control_plane",
    label: "控制与业务面",
    status: "unobserved",
    active_units: 0,
    total_units: 0,
    detail: "等待读取拓扑快照",
  },
  {
    zone_id: "compute_pool",
    label: "受管计算节点池",
    status: "unobserved",
    active_units: 0,
    total_units: 0,
    detail: "等待读取拓扑快照",
  },
  {
    zone_id: "state_witness",
    label: "权威状态与存储见证",
    status: "unobserved",
    active_units: 0,
    total_units: 0,
    detail: "等待读取拓扑快照",
  },
];

const STATUS_LABELS: Record<TopologyZoneSummary["status"], string> = {
  healthy: "健康",
  degraded: "部分降级",
  unready: "未就绪",
  unobserved: "未采集",
};

/**
 * 4-zone enterprise cluster topology view.
 * Uses CSS Grid cards for all labels/badges + inline SVG arrows for flow links,
 * preventing SVG text/pill overlap across font metrics and viewports.
 */
export function ClusterTopologyDiagram({ zones, loading = false }: ClusterTopologyDiagramProps) {
  const items = zones && zones.length === 4 ? zones : DEFAULT_ZONES;

  return (
    <section className="admin-topology-panel" aria-label="四区域集群拓扑视图">
      <div className="admin-panel-header">
        <div>
          <h2 className="admin-section-title">四区域集群架构拓扑</h2>
          <p className="admin-section-subtitle">
            {zones
              ? "实时聚合接入网关、控制面、计算节点池与权威存储见证状态。"
              : loading
                ? "正在读取只读拓扑快照…"
                : "首屏不自动发起业务请求；点击「读取拓扑快照」后按权威读源刷新。"}
          </p>
        </div>
        <span className="admin-chip-neutral">{zones ? "权威只读快照" : "等待显式读取"}</span>
      </div>

      <ol className="admin-topology-grid">
        {items.map((zone, index) => (
          <li key={zone.zone_id} className="admin-topology-step">
            <article className="admin-topology-card" data-zone-status={zone.status}>
              <div className="admin-topology-card-top">
                <span className="admin-topology-index">0{index + 1}</span>
                <span className="admin-zone-pill" data-zone-status={zone.status}>
                  {STATUS_LABELS[zone.status]}
                </span>
              </div>
              <h3 className="admin-topology-label">{zone.label}</h3>
              <p className="admin-topology-units">
                <span>
                  {zone.active_units} / {zone.total_units}
                </span>
                <span className="admin-topology-units-caption">活跃单元</span>
              </p>
              <p className="admin-topology-detail">{zone.detail ?? "无附加诊断说明"}</p>
            </article>
            {index < items.length - 1 ? (
              <span className="admin-topology-arrow" aria-hidden="true">
                <svg width="24" height="16" viewBox="0 0 24 16" fill="none">
                  <path
                    d="M2 8H20M15 3L20.5 8L15 13"
                    stroke="currentColor"
                    strokeWidth="1.5"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  />
                </svg>
              </span>
            ) : null}
          </li>
        ))}
      </ol>
    </section>
  );
}
