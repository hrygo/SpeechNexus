import { useCallback, useState } from "react";
import { EnterpriseMetricCard } from "@speechnexus/shared";
import {
  AdminReadError,
  type AdminJobsFunnel,
  type AdminObservabilityApi,
} from "../api/admin-observability-client";
import { TaskCenterHost } from "../task-center/TaskCenterHost";

export interface TaskRecoveryPageProps {
  api: AdminObservabilityApi;
}

export function TaskRecoveryPage({ api }: TaskRecoveryPageProps) {
  const [funnel, setFunnel] = useState<AdminJobsFunnel | null>(null);
  const [loading, setLoading] = useState(false);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const loadFunnel = useCallback(async () => {
    setLoading(true);
    setErrorCode(null);
    try {
      setFunnel(await api.getJobsFunnel());
    } catch (error) {
      setErrorCode(error instanceof AdminReadError ? error.code : "jobs_funnel_read_failed");
    } finally {
      setLoading(false);
    }
  }, [api]);

  return (
    <div className="admin-page-stack">
      <div className="admin-action-bar">
        <div>
          <h2 className="admin-section-title">任务四态漏斗与异常恢复控制台</h2>
          <p className="admin-section-subtitle">
            结果未知或隔离租约严禁直接发起盲目重试，请按右侧 4 步对账清单核验停止证据。
          </p>
        </div>
        <button
          type="button"
          className="admin-primary-btn"
          disabled={loading}
          onClick={() => void loadFunnel()}
        >
          {loading ? "读取漏斗中…" : "读取任务四态漏斗"}
        </button>
      </div>

      {errorCode ? (
        <div role="alert" className="admin-alert-box">
          任务漏斗读取失败（{errorCode}）。
        </div>
      ) : null}

      <section className="admin-kpi-grid" aria-label="任务四态漏斗指标">
        <EnterpriseMetricCard
          title="排队中（Queued）"
          value={funnel ? String(funnel.queued) : null}
          emptyText="待读取"
          trendText="等待算力槽位派发"
          state={funnel ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="执行中（Running）"
          value={funnel ? String(funnel.running) : null}
          emptyText="待读取"
          trendText="已持有算力租约的在途作业"
          state={funnel ? "ready" : "contract"}
        />
        <EnterpriseMetricCard
          title="待对账 / 未知态"
          value={funnel ? String(funnel.reconciling_unknown) : null}
          emptyText="待读取"
          trendText="含取消待确认与隔离租约"
          state={funnel ? "ready" : "contract"}
          trendSeverity={funnel && funnel.reconciling_unknown > 0 ? "warning" : "neutral"}
        />
        <EnterpriseMetricCard
          title="24 小时已终态"
          value={funnel ? String(funnel.terminal_24h) : null}
          emptyText="待读取"
          trendText="近 24 小时完成/失败/取消汇总"
          state={funnel ? "ready" : "contract"}
        />
      </section>

      <TaskCenterHost />
    </div>
  );
}

const DIGEST_PATTERN = /^sha256:[a-f0-9]{64}$/;

export function TaskRecoveryInspector({ api }: { api: AdminObservabilityApi }) {
  const [leaseId, setLeaseId] = useState("");
  const [evidenceDigest, setEvidenceDigest] = useState("");
  const [reason, setReason] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [receipt, setReceipt] = useState<string | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null);

  const canRelease =
    leaseId.trim().length >= 3 &&
    DIGEST_PATTERN.test(evidenceDigest.trim()) &&
    reason.trim().length >= 3 &&
    !submitting;

  async function handleRelease() {
    // Second-layer application guard: refuses execution even if DOM disabled attribute is stripped.
    if (!canRelease) return;
    setSubmitting(true);
    setErrorCode(null);
    setReceipt(null);
    try {
      const idempotencyKey = `qrel-${leaseId.trim()}-${evidenceDigest.trim().slice(7, 19)}`;
      const result = await api.releaseQuarantinedLease({
        leaseId: leaseId.trim(),
        idempotencyKey,
        evidenceDigest: evidenceDigest.trim(),
        observedAt: new Date().toISOString(),
        reason: reason.trim(),
      });
      setReceipt(
        `已确认释放租约 ${result.leaseId}（状态：${result.leaseState}${result.idempotentReplay ? " · 幂等重放" : ""}）`,
      );
    } catch (error) {
      setErrorCode(error instanceof AdminReadError ? error.code : "quarantine_release_failed");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <section className="admin-inspector-section" aria-label="四步安全恢复对账流程">
        <h3 className="admin-inspector-heading">4 步安全恢复对账清单</h3>
        <ol className="admin-reconcile-steps">
          <li>
            <strong>冻结盲目重跑</strong>：在原提交或取消结果未确认前，不新建同语义执行。
          </li>
          <li>
            <strong>查询原身份水位</strong>：在左侧任务详情页核对 `job_id`、取消回执与 SSE 水位。
          </li>
          <li>
            <strong>核验停止与释放双证据</strong>：确认底层推理实例已停止并取得 `sha256:` 证据摘要。
          </li>
          <li>
            <strong>释放隔离预算</strong>：仅在证据核验完成后按原幂等键释放隔离租约。
          </li>
        </ol>
      </section>

      <section className="admin-inspector-section" aria-label="隔离租约证据释放表单">
        <h3 className="admin-inspector-heading">隔离租约人工释放（带证据门禁）</h3>
        <div className="admin-form-stack">
          <label className="admin-field-label">
            隔离租约 ID
            <input
              type="text"
              className="admin-field-input"
              value={leaseId}
              onChange={(event) => setLeaseId(event.target.value)}
              placeholder="lease-quarantined-01"
            />
          </label>
          <label className="admin-field-label">
            停止证据摘要（sha256:64 位十六进制）
            <input
              type="text"
              className="admin-field-input"
              value={evidenceDigest}
              onChange={(event) => setEvidenceDigest(event.target.value)}
              placeholder="sha256:..."
            />
          </label>
          <label className="admin-field-label">
            核验原因说明
            <input
              type="text"
              className="admin-field-input"
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              placeholder="已核验实例停止并释放显存"
            />
          </label>
          <button
            type="button"
            className="admin-primary-btn"
            disabled={!canRelease}
            onClick={() => void handleRelease()}
          >
            {submitting ? "提交释放中…" : "确认证据并释放隔离租约"}
          </button>
        </div>

        {receipt ? (
          <p role="status" className="admin-empty-hint">
            {receipt}
          </p>
        ) : null}
        {errorCode ? (
          <p role="alert" className="admin-alert-box">
            隔离租约释放失败：{errorCode}
          </p>
        ) : null}
      </section>
    </>
  );
}
