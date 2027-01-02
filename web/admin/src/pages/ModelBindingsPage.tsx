import { useCallback, useState } from "react";
import {
  AdminReadError,
  type AdminObservabilityApi,
  type ModelBindingList,
  type ModelInstanceList,
  type ModelTierCombo,
} from "../api/admin-observability-client";
import { ModelTierComboCard } from "../components/ModelTierComboCard";

export interface ModelBindingsPageProps {
  api: AdminObservabilityApi;
  selectedTier: ModelTierCombo["tier"] | null;
  onSelectTier: (tier: ModelTierCombo["tier"]) => void;
  onDataLoaded?: (combos: readonly ModelTierCombo[]) => void;
}

const DEFAULT_TIERS: readonly ModelTierCombo[] = [
  {
    tier: "fast",
    status: "unqualified",
    qualified: false,
    binding_ids: [],
    active_instances: 0,
    active_slots: 0,
    max_active_slots: 0,
    declared_vram_mb: 0,
  },
  {
    tier: "quality",
    status: "unqualified",
    qualified: false,
    binding_ids: [],
    active_instances: 0,
    active_slots: 0,
    max_active_slots: 0,
    declared_vram_mb: 0,
  },
  {
    tier: "reference",
    status: "unqualified",
    qualified: false,
    binding_ids: [],
    active_instances: 0,
    active_slots: 0,
    max_active_slots: 0,
    declared_vram_mb: 0,
  },
];

export function ModelBindingsPage({
  api,
  selectedTier,
  onSelectTier,
  onDataLoaded,
}: ModelBindingsPageProps) {
  const [combos, setCombos] = useState<readonly ModelTierCombo[] | null>(null);
  const [instances, setInstances] = useState<ModelInstanceList | null>(null);
  const [bindings, setBindings] = useState<ModelBindingList | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const loadModels = useCallback(async () => {
    setLoading(true);
    setErrorCode(null);
    try {
      const [tierList, instanceList, bindingList] = await Promise.all([
        api.listModelTierCombos(),
        api.listModelInstances(),
        api.listModelBindings(),
      ]);
      setCombos(tierList.data);
      setInstances(instanceList);
      setBindings(bindingList);
      onDataLoaded?.(tierList.data);
    } catch (error) {
      setErrorCode(error instanceof AdminReadError ? error.code : "admin_models_read_failed");
    } finally {
      setLoading(false);
    }
  }, [api, onDataLoaded]);

  const cards = combos ?? DEFAULT_TIERS;

  return (
    <div className="admin-page-stack">
      <div className="admin-action-bar">
        <div>
          <h2 className="admin-section-title">模型档位组合与受管推理实例</h2>
          <p className="admin-section-subtitle">
            未取得完整资格报告的模型档位保持双层禁用，禁止跳过资格核验直接激活。
          </p>
        </div>
        <button
          type="button"
          className="admin-primary-btn"
          disabled={loading}
          onClick={() => void loadModels()}
        >
          {loading ? "读取模型目录中…" : "读取模型档位与实例"}
        </button>
      </div>

      {errorCode ? (
        <div role="alert" className="admin-alert-box">
          模型目录读取失败（{errorCode}）。
        </div>
      ) : null}

      <section className="admin-tier-grid" aria-label="极速、品质与参考三档模型组合">
        {cards.map((combo) => (
          <ModelTierComboCard
            key={combo.tier}
            combo={combo}
            selected={selectedTier === combo.tier}
            onInspect={onSelectTier}
          />
        ))}
      </section>

      <section className="admin-panel" aria-label="受管推理实例列表">
        <div className="admin-panel-header">
          <h2 className="admin-section-title">受管推理实例</h2>
          <span className="admin-chip-neutral">
            {instances ? `${instances.data.length} 条记录` : "等待读取"}
          </span>
        </div>
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">实例编号</th>
                <th scope="col">代次</th>
                <th scope="col">宿主节点</th>
                <th scope="col">资源池</th>
                <th scope="col">运行状态</th>
              </tr>
            </thead>
            <tbody>
              {instances && instances.data.length > 0 ? (
                instances.data.map((item) => (
                  <tr key={`${item.instance_id}-${item.generation}`}>
                    <td>
                      <code>{item.instance_id}</code>
                    </td>
                    <td>{item.generation}</td>
                    <td>{item.host_node_id}</td>
                    <td>{item.pool_id}</td>
                    <td>{item.state}</td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={5}>
                    {instances ? "当前暂无已登记受管推理实例。" : "点击上方按钮读取推理实例。"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>

      <section className="admin-panel" aria-label="已发布模型绑定清单">
        <div className="admin-panel-header">
          <h2 className="admin-section-title">模型绑定修订</h2>
          <span className="admin-chip-neutral">
            {bindings ? `${bindings.data.length} 项绑定` : "等待读取"}
          </span>
        </div>
        <div className="admin-table-wrap">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">绑定 ID</th>
                <th scope="col">任务域</th>
                <th scope="col">发布档位</th>
                <th scope="col">当前活跃修订</th>
                <th scope="col">状态</th>
              </tr>
            </thead>
            <tbody>
              {bindings && bindings.data.length > 0 ? (
                bindings.data.map((item) => (
                  <tr key={item.binding_id}>
                    <td>
                      <code>{item.binding_id}</code>
                    </td>
                    <td>{item.tasks.join(", ")}</td>
                    <td>{item.release_tier}</td>
                    <td>{item.current_revision ?? "未激活"}</td>
                    <td>{item.publication_status}</td>
                  </tr>
                ))
              ) : (
                <tr>
                  <td colSpan={5}>
                    {bindings ? "当前暂无已登记模型绑定。" : "点击上方按钮读取模型绑定列表。"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  );
}

export function ModelBindingsInspector({
  combos,
  selectedTier,
}: {
  combos: readonly ModelTierCombo[] | null;
  selectedTier: ModelTierCombo["tier"] | null;
}) {
  const active = combos?.find((item) => item.tier === selectedTier) ?? null;

  return (
    <>
      <section className="admin-inspector-section" aria-label="档位资格与绑定详情">
        <h3 className="admin-inspector-heading">档位检视摘要</h3>
        {active ? (
          <dl className="admin-kv-list">
            <div className="admin-kv-row">
              <dt>当前档位</dt>
              <dd>{active.tier}</dd>
            </div>
            <div className="admin-kv-row">
              <dt>资格状态</dt>
              <dd>{active.qualified ? "已发布合格" : "未获资格"}</dd>
            </div>
            <div className="admin-kv-row">
              <dt>活跃实例</dt>
              <dd>{active.active_instances}</dd>
            </div>
            <div className="admin-kv-row">
              <dt>声明显存</dt>
              <dd>{active.declared_vram_mb} MiB</dd>
            </div>
          </dl>
        ) : (
          <p className="admin-empty-hint">
            读取模型目录后，可在左侧卡片选择已合格档位查看绑定明细。
          </p>
        )}
      </section>

      <section className="admin-inspector-section" aria-label="平滑排水保护原则">
        <h3 className="admin-inspector-heading">平滑排水与换代约束</h3>
        <p className="admin-empty-hint">
          实例排水期间拒绝新准入，在途并发租约归零并取得停止与资源释放双证据前不归还显存预算。
        </p>
      </section>
    </>
  );
}
