import { useCallback, useMemo, useState } from "react";
import { VoicePersonaAvatar, WaveformScrubber } from "@speechnexus/shared";
import {
  AcousticVoiceError,
  type AcousticVoiceApi,
  type VoiceFamilyV2,
} from "../api/workbench-studio-client";

export interface SharedVoicesPageProps {
  acousticApi: AcousticVoiceApi;
  families: readonly VoiceFamilyV2[];
  selectedVoiceId: string | null;
  onFamiliesLoaded: (next: readonly VoiceFamilyV2[]) => void;
  onSelectVoice: (voiceId: string) => void;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
}

type SourceFilter = "all" | "builtin" | "designed" | "cloned";

const SOURCE_LABELS: Record<SourceFilter, string> = {
  all: "全部来源",
  builtin: "系统内置",
  designed: "音色设计",
  cloned: "音色克隆",
};

const VOICE_PREVIEW_PEAKS = [
  0.28, 0.44, 0.72, 0.62, 0.86, 0.58, 0.46, 0.78, 0.68, 0.52, 0.64, 0.36,
] as const;

/**
 * Screen 14: Shared Voice Library (Source/scenario filtering, 2x3 high-density
 * voice persona grid, immutable VoiceRevision timeline with atomic v2 -> v1 CAS
 * rollback, and DeletionPreflightDrawer).
 */
export function SharedVoicesPage({
  acousticApi,
  families,
  selectedVoiceId,
  onFamiliesLoaded,
  onSelectVoice,
  onAuditionTrack,
}: SharedVoicesPageProps) {
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [loading, setLoading] = useState(false);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [playingId, setPlayingId] = useState<string | null>(null);
  const [timeMs, setTimeMs] = useState(0);

  const loadFamilies = useCallback(
    async (filter: SourceFilter = sourceFilter) => {
      setLoading(true);
      setErrorText(null);
      try {
        const res = await acousticApi.listVoiceFamiliesV2(
          filter === "all" ? {} : { source_type: filter },
        );
        onFamiliesLoaded(res.data);
        if (res.data.length > 0 && !selectedVoiceId) {
          onSelectVoice(res.data[0]!.voice_id);
        }
      } catch (error) {
        setErrorText(
          error instanceof AcousticVoiceError
            ? `读取共享音色库失败（${error.code}）`
            : "当前部署暂未返回 v2 共享音色目录，请确认语音底座服务已就绪。",
        );
      } finally {
        setLoading(false);
      }
    },
    [acousticApi, onFamiliesLoaded, onSelectVoice, selectedVoiceId, sourceFilter],
  );

  const filtered = useMemo(
    () =>
      sourceFilter === "all"
        ? families
        : families.filter((item) => item.source_type === sourceFilter),
    [families, sourceFilter],
  );

  return (
    <div className="wb-page-stack">
      <div className="wb-action-bar">
        <div className="wb-action-group" role="group" aria-label="按音色来源筛选">
          {(["all", "builtin", "designed", "cloned"] as const).map((key) => (
            <button
              key={key}
              type="button"
              className="wb-pill-btn"
              aria-pressed={sourceFilter === key}
              onClick={() => setSourceFilter(key)}
            >
              {SOURCE_LABELS[key]}
            </button>
          ))}
        </div>
        <button
          type="button"
          className="wb-voice-btn"
          disabled={loading}
          onClick={() => void loadFamilies(sourceFilter)}
        >
          {loading ? "读取共享音色库中…" : "读取共享音色库"}
        </button>
      </div>

      {errorText ? (
        <p role="alert" className="wb-alert-box">
          {errorText}
        </p>
      ) : null}

      <section className="wb-panel" aria-label="共享音色画像网格">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">团队共享音色画像目录（2×3 高密度网格）</h2>
            <p className="wb-section-subtitle">
              展示已发布的不可变音色家族与活跃修订指针；点击卡片在右侧查看版本时间轴并执行原子回滚。
            </p>
          </div>
          <span className="wb-mono-meta">共 {filtered.length} 款音色</span>
        </div>

        {filtered.length === 0 ? (
          <p className="wb-empty-hint">
            点击右上角「读取共享音色库」通过 `GET /v2/nexus/voices`
            读取当前部署发布的不可变音色家族。
          </p>
        ) : (
          <div className="wb-grid-3">
            {filtered.map((family) => {
              const isSelected = selectedVoiceId === family.voice_id;
              const isPlaying = playingId === family.voice_id;
              return (
                <article
                  key={family.voice_id}
                  className="wb-voice-card"
                  data-selected={isSelected ? "true" : "false"}
                >
                  <div className="wb-voice-head">
                    <div className="wb-voice-identity">
                      <VoicePersonaAvatar voiceId={family.voice_id} size={36} decorative />
                      <div>
                        <h3 className="wb-card-title">{family.display_name}</h3>
                        <span className="wb-mono-meta">
                          {family.voice_id} · 默认 r{family.active_revision ?? "未激活"}
                        </span>
                      </div>
                    </div>
                    <span className="wb-tag-pill">{SOURCE_LABELS[family.source_type]}</span>
                  </div>

                  <div className="wb-chip-row">
                    {family.languages.map((lang) => (
                      <span key={lang} className="wb-chip">
                        {lang}
                      </span>
                    ))}
                    {family.audio_formats.map((fmt) => (
                      <span key={fmt} className="wb-chip">
                        {fmt.toUpperCase()}
                      </span>
                    ))}
                  </div>

                  <WaveformScrubber
                    label={`${family.display_name} 音色试听`}
                    peaks={VOICE_PREVIEW_PEAKS}
                    durationMs={9000}
                    currentTimeMs={isPlaying ? timeMs : 0}
                    playing={isPlaying}
                    accent="voice"
                    onSeek={(ms) => {
                      setPlayingId(family.voice_id);
                      setTimeMs(ms);
                    }}
                    onTogglePlay={() => {
                      setPlayingId(isPlaying ? null : family.voice_id);
                      onAuditionTrack?.(
                        family.display_name,
                        `共享音色 r${family.active_revision ?? "-"}`,
                        9000,
                      );
                    }}
                  />

                  <button
                    type="button"
                    className="wb-secondary-btn"
                    aria-pressed={isSelected}
                    onClick={() => onSelectVoice(family.voice_id)}
                  >
                    {isSelected ? "当前已选中" : "管理不可变版本"}
                  </button>
                </article>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}

export interface SharedVoicesInspectorProps {
  acousticApi: AcousticVoiceApi;
  family: VoiceFamilyV2 | null;
  drawerOpen: boolean;
  onToggleDrawer: () => void;
  onFamilyActivated: (voiceId: string, nextActiveRevision: string) => void;
}

export function SharedVoicesInspector({
  acousticApi,
  family,
  drawerOpen,
  onToggleDrawer,
  onFamilyActivated,
}: SharedVoicesInspectorProps) {
  const [auditionLine, setAuditionLine] = useState(
    "声枢企业内网语音平台，确保音色版本可追溯可回滚。",
  );
  const [activatingRev, setActivatingRev] = useState<string | null>(null);
  const [receiptText, setReceiptText] = useState<string | null>(null);
  const [errorText, setErrorText] = useState<string | null>(null);

  async function handleActivateRevision(targetRevision: string, isAlreadyActive: boolean) {
    // Second-layer application guard: never fires CAS activation when revision is already active or busy.
    if (!family || isAlreadyActive || activatingRev !== null) return;
    setActivatingRev(targetRevision);
    setReceiptText(null);
    setErrorText(null);
    try {
      const receipt = await acousticApi.activateVoiceRevision(
        family.voice_id,
        targetRevision,
        {
          expected_active_revision: family.active_revision,
          reason: `workbench_rollback_to_r${targetRevision}`,
        },
        `voice-act-${family.voice_id}-r${targetRevision}-${family.active_revision ?? "none"}`,
      );
      onFamilyActivated(family.voice_id, receipt.active_revision);
      setReceiptText(
        `已将 ${receipt.voice_id} 默认版本原子切换为 r${receipt.active_revision}（原 r${receipt.previous_active_revision ?? "无"}${receipt.replayed ? " · 幂等重放" : ""}）。`,
      );
    } catch (error) {
      setErrorText(
        error instanceof AcousticVoiceError
          ? `版本指针切换失败（${error.code}）`
          : "版本指针切换失败，请刷新确认当前活跃修订号。",
      );
    } finally {
      setActivatingRev(null);
    }
  }

  return (
    <>
      <section className="wb-inspector-section" aria-label="自定义台词即时试听">
        <h3 className="wb-inspector-heading">自定义业务台词试听</h3>
        <label className="wb-field-label">
          试听台词
          <textarea
            rows={2}
            className="wb-field-textarea"
            value={auditionLine}
            onChange={(event) => setAuditionLine(event.target.value)}
          />
        </label>
        <p className="wb-empty-hint">
          选中音色：
          {family
            ? `${family.display_name}（r${family.active_revision ?? "-"}）`
            : "请先在左侧读取并选择音色"}
        </p>
      </section>

      <section className="wb-inspector-section" aria-label="不可变版本时间轴与原子回滚">
        <h3 className="wb-inspector-heading">不可变版本时间轴（CAS 无损回滚）</h3>
        {!family ? (
          <p className="wb-empty-hint">
            选择音色家族后可查看历史不可变版本快照，并一键将默认指针在已发布修订间无损回滚（如 v2 →
            v1）。
          </p>
        ) : (
          <ul className="wb-timeline-list">
            {family.revisions.map((item) => {
              const isCurrent = item.selected || item.revision === family.active_revision;
              const disabled = isCurrent || item.status !== "published" || activatingRev !== null;
              return (
                <li key={item.revision_id} className="wb-timeline-item">
                  <div>
                    <strong className="wb-mono-meta">
                      v{item.revision} · {item.status}
                    </strong>
                    <div className="wb-empty-hint">
                      {isCurrent ? "当前默认活跃版本" : `发布于 ${item.published_at.slice(0, 10)}`}
                    </div>
                  </div>
                  <button
                    type="button"
                    className="wb-voice-btn"
                    disabled={disabled}
                    onClick={() => void handleActivateRevision(item.revision, disabled)}
                  >
                    {isCurrent
                      ? "当前默认版本"
                      : activatingRev === item.revision
                        ? "切换中…"
                        : `回滚为 v${item.revision}`}
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        {receiptText ? (
          <p role="status" className="wb-status-box">
            {receiptText}
          </p>
        ) : null}
        {errorText ? (
          <p role="alert" className="wb-alert-box">
            {errorText}
          </p>
        ) : null}
      </section>

      <section className="wb-inspector-section" aria-label="音色删除预检入口">
        <h3 className="wb-inspector-heading">安全删除预检</h3>
        <button
          type="button"
          className="wb-secondary-btn"
          aria-expanded={drawerOpen}
          onClick={onToggleDrawer}
        >
          {drawerOpen ? "收起删除预检抽屉" : "打开删除预检抽屉"}
        </button>
      </section>
    </>
  );
}
