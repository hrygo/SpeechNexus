import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ContractIdentityAlert,
  SidebarStatusCard,
  WorkstationShell,
  type CommandItem,
  type WorkstationNavItem,
} from "@speechnexus/shared";
import {
  AdminObservabilityClient,
  type AdminObservabilityApi,
  type ClusterTopologySnapshot,
  type ModelTierCombo,
} from "./api/admin-observability-client";
import { ModelBindingsInspector, ModelBindingsPage } from "./pages/ModelBindingsPage";
import { ObservabilityAuditInspector, ObservabilityPage } from "./pages/ObservabilityPage";
import { OverviewInspector, OverviewTopologyPage } from "./pages/OverviewTopologyPage";
import { ProfilesInspector, ProfilesLexiconPage } from "./pages/ProfilesLexiconPage";
import { TaskRecoveryInspector, TaskRecoveryPage } from "./pages/TaskRecoveryPage";
import { WorkspaceUsageInspector, WorkspacesBudgetPage } from "./pages/WorkspacesBudgetPage";

import "./admin-workstation.css";

export type AdminRouteId =
  "overview" | "observability" | "models" | "workspaces" | "profiles" | "tasks";

interface AdminRouteMeta {
  id: AdminRouteId;
  path: string;
  label: string;
  group: string;
  title: string;
  subtitle: string;
  inspectorTitle: string;
  code: string;
}

const ADMIN_ROUTES: readonly AdminRouteMeta[] = [
  {
    id: "overview",
    path: "/overview",
    label: "运行总览与拓扑",
    group: "集群运行监控",
    title: "平台运行总览与拓扑",
    subtitle: "读取四区域集群拓扑、计算节点显存预算与部署能力三态诊断，首屏不自动发业务请求。",
    inspectorTitle: "存储见证与边界",
    code: "03",
  },
  {
    id: "observability",
    path: "/observability",
    label: "监控与可观测性",
    group: "集群运行监控",
    title: "运行监控与可观测性中心",
    subtitle: "探活过滤黄金信号、五流水线 P50/P95/P99 分位延迟矩阵与 30 天 SLO 可用性热力带。",
    inspectorTitle: "审计事件检查器",
    code: "04",
  },
  {
    id: "models",
    path: "/models",
    label: "模型组合与绑定",
    group: "算力与模型治理",
    title: "模型组合与节点绑定",
    subtitle: "极速/品质/参考三档模型组合对比、受管推理实例槽位与绑定发布修订清单。",
    inspectorTitle: "档位与排水检查器",
    code: "05",
  },
  {
    id: "workspaces",
    path: "/workspaces",
    label: "工作区与预算池",
    group: "算力与模型治理",
    title: "工作区与算力预算池",
    subtitle: "全平台资源池槽位容量、共享工作空间管理与近 7 日作业用量聚合。",
    inspectorTitle: "7 日用量检查器",
    code: "06",
  },
  {
    id: "profiles",
    path: "/profiles",
    label: "场景预设与词典",
    group: "业务治理与恢复",
    title: "场景预设与发音词典",
    subtitle: "静音停顿切句非破坏性阈值预览与不可变场景预设草稿生命周期管理。",
    inspectorTitle: "修订治理说明",
    code: "07",
  },
  {
    id: "tasks",
    path: "/tasks",
    label: "任务队列与恢复",
    group: "业务治理与恢复",
    title: "任务队列与异常恢复",
    subtitle: "四态任务漏斗、持久 SSE 水位流、取消响应核验与 4 步隔离租约安全释放。",
    inspectorTitle: "4 步安全恢复检查器",
    code: "08",
  },
];

function resolveRouteFromLocation(): AdminRouteId {
  if (typeof window === "undefined") return "overview";
  const params = new URLSearchParams(window.location.search);
  const queryView = params.get("view");
  const normalizedPath = window.location.pathname
    .replace(/^\/admin(?=\/|$)/, "")
    .replace(/\/+$/, "");
  const candidate = (queryView ?? normalizedPath.replace(/^\//, "")).toLowerCase();
  const matched = ADMIN_ROUTES.find((item) => item.id === candidate);
  return matched ? matched.id : "overview";
}

function navIcon(id: AdminRouteId) {
  switch (id) {
    case "overview":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect x="2" y="2" width="5" height="5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
          <rect x="9" y="2" width="5" height="5" rx="1.2" stroke="currentColor" strokeWidth="1.4" />
          <rect
            x="5.5"
            y="9"
            width="5"
            height="5"
            rx="1.2"
            stroke="currentColor"
            strokeWidth="1.4"
          />
          <path d="M4.5 7v1h7V7M8 8v1" stroke="currentColor" strokeWidth="1.3" />
        </svg>
      );
    case "observability":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M2 10.5h2.5l1.6-4.5 2.4 6 1.8-3.5H14"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case "models":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M8 2.5L13.5 5.5 8 8.5 2.5 5.5 8 2.5Z"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinejoin="round"
          />
          <path
            d="M2.5 8.5L8 11.5l5.5-3M2.5 11.2L8 14.2l5.5-3"
            stroke="currentColor"
            strokeWidth="1.3"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
    case "workspaces":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect
            x="2"
            y="2.5"
            width="12"
            height="4.5"
            rx="1.2"
            stroke="currentColor"
            strokeWidth="1.4"
          />
          <rect
            x="2"
            y="9"
            width="5.2"
            height="4.5"
            rx="1.2"
            stroke="currentColor"
            strokeWidth="1.4"
          />
          <rect
            x="8.8"
            y="9"
            width="5.2"
            height="4.5"
            rx="1.2"
            stroke="currentColor"
            strokeWidth="1.4"
          />
        </svg>
      );
    case "profiles":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
          />
          <circle cx="5.5" cy="4.5" r="1.4" fill="currentColor" />
          <circle cx="10.5" cy="8" r="1.4" fill="currentColor" />
          <circle cx="6.5" cy="11.5" r="1.4" fill="currentColor" />
        </svg>
      );
    case "tasks":
      return (
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M13 8a5 5 0 1 1-1.3-3.4M13 2.8v2.7h-2.7"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      );
  }
}

export interface AppProps {
  api?: AdminObservabilityApi;
  initialRoute?: AdminRouteId;
}

export function App({ api, initialRoute }: AppProps = {}) {
  const resolvedApi = useMemo(() => api ?? new AdminObservabilityClient(), [api]);
  const [route, setRoute] = useState<AdminRouteId>(
    () => initialRoute ?? resolveRouteFromLocation(),
  );
  const [topologySnapshot, setTopologySnapshot] = useState<ClusterTopologySnapshot | null>(null);
  const [tierCombos, setTierCombos] = useState<readonly ModelTierCombo[] | null>(null);
  const [selectedTier, setSelectedTier] = useState<ModelTierCombo["tier"] | null>(null);

  const navigate = useCallback((next: AdminRouteId) => {
    setRoute(next);
    if (typeof window !== "undefined") {
      const target = ADMIN_ROUTES.find((item) => item.id === next);
      if (target) {
        const prefix = window.location.pathname.startsWith("/admin") ? "/admin" : "";
        const nextUrl = next === "overview" ? `${prefix || "/"}` : `${prefix}${target.path}`;
        try {
          window.history.pushState({ route: next }, "", nextUrl);
        } catch {
          // Ignore pushState restrictions in synthetic test origins.
        }
      }
    }
  }, []);

  useEffect(() => {
    function onPopState() {
      setRoute(resolveRouteFromLocation());
    }
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const currentMeta = ADMIN_ROUTES.find((item) => item.id === route) ?? ADMIN_ROUTES[0]!;

  const navItems: WorkstationNavItem[] = ADMIN_ROUTES.map((item) => ({
    id: item.id,
    label: item.label,
    group: item.group,
    active: item.id === route,
    accent: "structural",
    badge: item.code,
    icon: navIcon(item.id),
    onSelect: () => navigate(item.id),
  }));

  const commands: CommandItem[] = ADMIN_ROUTES.map((item) => ({
    id: `nav-${item.id}`,
    title: `${item.code} ${item.title}`,
    subtitle: `${item.label}（${item.path}）`,
    group: item.group,
    accent: "structural",
    onSelect: () => navigate(item.id),
  }));

  const sidebarHealth =
    topologySnapshot === null
      ? "unknown"
      : topologySnapshot.storage_witness.database_status === "ok" &&
          topologySnapshot.storage_witness.object_storage_status === "ok"
        ? "ready"
        : "degraded";

  const sidebarDetail = topologySnapshot
    ? `${topologySnapshot.nodes.length} 节点 · 隔离租约 ${topologySnapshot.storage_witness.quarantined_leases}`
    : "只读就绪 · 待显式读取";

  const inspector =
    route === "overview" ? (
      <OverviewInspector snapshot={topologySnapshot} />
    ) : route === "observability" ? (
      <ObservabilityAuditInspector api={resolvedApi} />
    ) : route === "models" ? (
      <ModelBindingsInspector combos={tierCombos} selectedTier={selectedTier} />
    ) : route === "workspaces" ? (
      <WorkspaceUsageInspector api={resolvedApi} />
    ) : route === "profiles" ? (
      <ProfilesInspector />
    ) : (
      <TaskRecoveryInspector api={resolvedApi} />
    );

  return (
    <WorkstationShell
      tone="admin"
      brandSubtitle="平台管理中心"
      surfaces={[
        { tone: "workbench", label: "语音工作台", href: "/workbench", active: false },
        {
          tone: "admin",
          label: "平台管理中心",
          active: true,
          onSelect: () => navigate("overview"),
        },
      ]}
      navItems={navItems}
      sidebarStatus={
        <SidebarStatusCard
          health={sidebarHealth}
          primaryLabel="管理控制面"
          secondaryDetail={sidebarDetail}
          badgeText={currentMeta.code}
        />
      }
      pageTitle={currentMeta.title}
      pageSubtitle={currentMeta.subtitle}
      inspectorTitle={currentMeta.inspectorTitle}
      inspector={inspector}
      defaultInspectorOpen={false}
      commands={commands}
      deploymentAlert={<ContractIdentityAlert />}
      boundaryLabel="共享部署 · 无登录与角色隔离"
    >
      {route === "overview" ? (
        <OverviewTopologyPage api={resolvedApi} onTopologyLoaded={setTopologySnapshot} />
      ) : route === "observability" ? (
        <ObservabilityPage api={resolvedApi} />
      ) : route === "models" ? (
        <ModelBindingsPage
          api={resolvedApi}
          selectedTier={selectedTier}
          onSelectTier={setSelectedTier}
          onDataLoaded={setTierCombos}
        />
      ) : route === "workspaces" ? (
        <WorkspacesBudgetPage api={resolvedApi} />
      ) : route === "profiles" ? (
        <ProfilesLexiconPage />
      ) : (
        <TaskRecoveryPage api={resolvedApi} />
      )}
    </WorkstationShell>
  );
}
