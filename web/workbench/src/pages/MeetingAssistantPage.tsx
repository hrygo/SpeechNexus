import { useCallback, useId, useState, type ReactNode } from "react";
import { WaveformScrubber } from "@speechnexus/shared";
import {
  WorkbenchResponseError,
  type Contracts,
  type WorkbenchClient,
} from "../manuscripts/workbench-client";

type MeetingTopicChapter = Contracts["MeetingStructuredMinutes"]["chapters"][number];
type MeetingActionItem = Contracts["MeetingStructuredMinutes"]["action_items"][number];

const LLM_STATUS_COPY: Record<
  Contracts["MeetingStructuredMinutes"]["llm_summary_status"],
  { label: string; detail: string }
> = {
  ready: {
    label: "内网纪要就绪",
    detail: "结构化统计与服务端配置的内网摘要均已生成。",
  },
  pending: {
    label: "内网纪要排队中",
    detail: "离线说话人占比、章节轴与速记已就绪，摘要任务仍在执行。",
  },
  disabled: {
    label: "内网 LLM 已关闭（离线统计完整可用）",
    detail:
      "当前部署未开启内网文本模型且绝不回退公有云；说话人占比、章节轴、待办与原声摘录完全基于本地转写与速记生成。",
  },
  failed: {
    label: "内网摘要生成失败",
    detail: "离线结构化统计与原声摘录仍保持完整可读。",
  },
};

const QUOTE_PEAKS = [
  0.22, 0.45, 0.72, 0.58, 0.86, 0.64, 0.42, 0.36, 0.68, 0.84, 0.52, 0.38, 0.62, 0.76, 0.44, 0.3,
] as const;

function formatClock(ms: number): string {
  const sec = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(sec / 60);
  const rem = sec % 60;
  return `${String(mins).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
}

export interface MeetingAssistantPageProps {
  workbench: WorkbenchClient;
  structured: Contracts["MeetingStructuredMinutes"] | null;
  onStructuredLoaded: (next: Contracts["MeetingStructuredMinutes"]) => void;
  onAuditionTrack?: (title: string, sourceLabel: string, durationMs: number) => void;
  children?: ReactNode;
}

/**
 * Screen 16: Meeting Assistant & Structured Minutes Replay Stage.
 * Renders archived meetings, speaker_shares bar, clickable topic chapters,
 * decisions/checkable action_items/risks cards, and verbatim quotes with waveform jump,
 * while preserving the production MeetingHost workflow below.
 */
export function MeetingAssistantPage({
  workbench,
  structured,
  onStructuredLoaded,
  onAuditionTrack,
  children,
}: MeetingAssistantPageProps) {
  const [projectId, setProjectId] = useState("");
  const [meetingId, setMeetingId] = useState("");
  const [meetings, setMeetings] = useState<readonly Contracts["Meeting"][]>([]);
  const [busy, setBusy] = useState(false);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [statusText, setStatusText] = useState<string | null>(null);
  const [activeQuoteId, setActiveQuoteId] = useState<string | null>(null);
  const [quoteSeekMs, setQuoteSeekMs] = useState(0);

  const projectInputId = useId();
  const meetingInputId = useId();

  const canLoadMeetings = !busy && projectId.trim().length > 0;
  const canLoadStructured = !busy && meetingId.trim().length > 0;

  const loadMeetings = useCallback(async () => {
    // Second-layer application guard.
    if (!canLoadMeetings) return;
    setBusy(true);
    setErrorText(null);
    setStatusText(null);
    try {
      const page = await workbench.projectMeetings(projectId.trim());
      setMeetings(page.data);
      setStatusText(`已读取项目 ${projectId.trim()} 的 ${page.data.length} 条归档会议。`);
    } catch (error) {
      setErrorText(
        error instanceof WorkbenchResponseError
          ? `读取归档会议列表失败（${error.status} · ${error.code}）：${error.message}`
          : "当前部署暂未响应项目会议列表接口。",
      );
    } finally {
      setBusy(false);
    }
  }, [canLoadMeetings, projectId, workbench]);

  const loadStructuredById = useCallback(
    async (targetMeetingId: string) => {
      const cleanId = targetMeetingId.trim();
      if (!cleanId || busy) return;
      setBusy(true);
      setErrorText(null);
      setStatusText(null);
      try {
        const next = await workbench.structuredMinutes(cleanId);
        setMeetingId(cleanId);
        onStructuredLoaded(next);
        setStatusText(`已载入会议 ${cleanId} 的结构化纪要投影（版本 r${next.source_revision}）。`);
      } catch (error) {
        setErrorText(
          error instanceof WorkbenchResponseError
            ? `读取结构化纪要失败（${error.status} · ${error.code}）：${error.message}`
            : "当前部署暂未响应结构化会议纪要接口。",
        );
      } finally {
        setBusy(false);
      }
    },
    [busy, onStructuredLoaded, workbench],
  );

  const toggleActionItem = useCallback(
    async (item: MeetingActionItem) => {
      if (!structured || !item.bookmark_id || togglingId !== null) return;
      setTogglingId(item.id);
      setErrorText(null);
      try {
        const updated = await workbench.updateMeetingBookmark(
          structured.meeting_id,
          item.bookmark_id,
          { checked: !item.checked },
        );
        onStructuredLoaded({
          ...structured,
          action_items: structured.action_items.map((entry) =>
            entry.id === item.id ? { ...entry, checked: updated.checked } : entry,
          ),
        });
      } catch (error) {
        setErrorText(
          error instanceof WorkbenchResponseError
            ? `更新待办勾选状态失败（${error.status} · ${error.code}）：${error.message}`
            : "更新待办状态失败，请重试。",
        );
      } finally {
        setTogglingId(null);
      }
    },
    [onStructuredLoaded, structured, togglingId, workbench],
  );

  return (
    <div className="wb-page-stack">
      <section className="wb-panel" aria-label="归档会议结构化纪要与回放检索">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">结构化会议纪要与回放视图</h2>
            <p className="wb-section-subtitle">
              显式读取归档会议的说话人占比、议题章节轴、决议/待办/风险清单与可跳转原声摘录。
            </p>
          </div>
          {structured ? (
            <span className="wb-tag-pill">
              {LLM_STATUS_COPY[structured.llm_summary_status].label}
            </span>
          ) : null}
        </div>

        <div className="wb-inline-query-grid">
          <label className="wb-field-label" htmlFor={projectInputId}>
            项目编号（可选列表查询）
            <input
              id={projectInputId}
              type="text"
              className="wb-field-input"
              placeholder="例如 project-demo"
              value={projectId}
              onChange={(event) => setProjectId(event.target.value)}
            />
          </label>
          <button
            type="button"
            className="wb-secondary-btn"
            disabled={!canLoadMeetings}
            onClick={() => void loadMeetings()}
          >
            读取项目会议列表
          </button>

          <label className="wb-field-label" htmlFor={meetingInputId}>
            会议编号（结构化纪要）
            <input
              id={meetingInputId}
              type="text"
              className="wb-field-input"
              placeholder="例如 meeting-q1-review"
              value={meetingId}
              onChange={(event) => setMeetingId(event.target.value)}
            />
          </label>
          <button
            type="button"
            className="wb-primary-btn"
            disabled={!canLoadStructured}
            onClick={() => void loadStructuredById(meetingId)}
          >
            读取结构化纪要
          </button>
        </div>

        {statusText ? (
          <p role="status" className="wb-status-box">
            {statusText}
          </p>
        ) : null}
        {errorText ? (
          <p role="alert" className="wb-error-box">
            {errorText}
          </p>
        ) : null}

        {meetings.length > 0 ? (
          <div className="wb-meeting-chips" role="group" aria-label="归档会议快速切换">
            {meetings.map((entry) => (
              <button
                key={entry.id}
                type="button"
                className="wb-pill-btn"
                aria-pressed={structured?.meeting_id === entry.id}
                onClick={() => void loadStructuredById(entry.id)}
              >
                {entry.display_name} · {entry.status}
              </button>
            ))}
          </div>
        ) : null}

        {structured ? (
          <div className="wb-structured-minutes">
            <p className="wb-empty-hint">{LLM_STATUS_COPY[structured.llm_summary_status].detail}</p>

            {structured.speaker_shares.length > 0 ? (
              <div className="wb-shares-block" role="group" aria-label="参会说话人时长占比">
                <h3 className="wb-card-title">参会说话人发言占比</h3>
                <div className="wb-shares-bar" role="presentation">
                  {structured.speaker_shares.map((share, idx) => (
                    <span
                      key={share.speaker}
                      className={`wb-share-seg wb-share-seg-${((idx % 4) + 1) as 1 | 2 | 3 | 4}`}
                      style={{ flexGrow: Math.max(0.05, share.share_ratio) }}
                      title={`${share.speaker} ${(share.share_ratio * 100).toFixed(1)}%`}
                    />
                  ))}
                </div>
                <ul className="wb-shares-legend">
                  {structured.speaker_shares.map((share, idx) => (
                    <li key={share.speaker} className="wb-share-legend-item">
                      <span
                        className={`wb-share-swatch wb-share-seg-${((idx % 4) + 1) as 1 | 2 | 3 | 4}`}
                        aria-hidden="true"
                      />
                      <span>{share.speaker}</span>
                      <span className="wb-mono-meta">
                        {(share.share_ratio * 100).toFixed(1)}% · {share.turn_count} 轮 ·{" "}
                        {formatClock(share.duration_ms)}
                      </span>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}

            {structured.chapters.length > 0 ? (
              <div className="wb-chapters-block" role="group" aria-label="议题章节时间轴">
                <h3 className="wb-card-title">议题章节时间轴</h3>
                <div className="wb-chapter-strip">
                  {structured.chapters.map((chapter) => (
                    <button
                      key={chapter.index}
                      type="button"
                      className="wb-chapter-card"
                      onClick={() =>
                        onAuditionTrack?.(
                          `章节 ${chapter.index + 1}：${chapter.title}`,
                          `会议 ${structured.meeting_id}`,
                          Math.max(1000, chapter.end_ms - chapter.start_ms),
                        )
                      }
                    >
                      <span className="wb-mono-meta">
                        {formatClock(chapter.start_ms)} – {formatClock(chapter.end_ms)}
                      </span>
                      <strong>{chapter.title}</strong>
                    </button>
                  ))}
                </div>
              </div>
            ) : null}

            <div className="wb-grid-3" role="group" aria-label="结构化决议待办与风险清单">
              <article className="wb-health-card">
                <h3 className="wb-card-title">会议决议 ({structured.decisions.length})</h3>
                {structured.decisions.length === 0 ? (
                  <p className="wb-empty-hint">暂无记录决议。</p>
                ) : (
                  <ul className="wb-compact-list">
                    {structured.decisions.map((decision) => (
                      <li key={decision.id}>
                        <span className="wb-mono-meta">{formatClock(decision.timestamp_ms)}</span>{" "}
                        <span>{decision.summary}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </article>

              <article className="wb-health-card">
                <h3 className="wb-card-title">可勾选待办 ({structured.action_items.length})</h3>
                {structured.action_items.length === 0 ? (
                  <p className="wb-empty-hint">暂无记录待办。</p>
                ) : (
                  <ul className="wb-compact-list">
                    {structured.action_items.map((item) => (
                      <li key={item.id}>
                        <label className="wb-checkbox-row">
                          <input
                            type="checkbox"
                            checked={item.checked}
                            disabled={item.bookmark_id === null || togglingId === item.id}
                            onChange={() => void toggleActionItem(item)}
                          />
                          <span>
                            {item.text}
                            {item.assignee_label ? `（${item.assignee_label}）` : ""}
                          </span>
                        </label>
                      </li>
                    ))}
                  </ul>
                )}
              </article>

              <article className="wb-health-card">
                <h3 className="wb-card-title">风险与待确认 ({structured.risks.length})</h3>
                {structured.risks.length === 0 ? (
                  <p className="wb-empty-hint">暂无记录风险。</p>
                ) : (
                  <ul className="wb-compact-list">
                    {structured.risks.map((risk) => (
                      <li key={risk.id}>
                        <span className="wb-mono-meta">{formatClock(risk.timestamp_ms)}</span>{" "}
                        <span>{risk.summary}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </article>
            </div>

            {structured.verbatim_quotes.length > 0 ? (
              <div className="wb-quotes-block" role="group" aria-label="原声摘录与波形回放">
                <h3 className="wb-card-title">原声摘录与波形跳转</h3>
                <div className="wb-grid-2">
                  {structured.verbatim_quotes.map((quote) => {
                    const durationMs = Math.max(1000, quote.end_ms - quote.start_ms);
                    const isPlaying = activeQuoteId === quote.id;
                    return (
                      <article key={quote.id} className="wb-quote-card">
                        <div className="wb-work-head">
                          <strong>{quote.speaker}</strong>
                          <span className="wb-mono-meta">
                            {formatClock(quote.start_ms)} – {formatClock(quote.end_ms)}
                          </span>
                        </div>
                        <p className="wb-section-subtitle">“{quote.text}”</p>
                        <WaveformScrubber
                          label={`原声摘录波形：${quote.speaker}`}
                          peaks={QUOTE_PEAKS}
                          durationMs={durationMs}
                          currentTimeMs={isPlaying ? quoteSeekMs : 0}
                          playing={isPlaying}
                          accent="voice"
                          onSeek={(ms) => {
                            setActiveQuoteId(quote.id);
                            setQuoteSeekMs(ms);
                          }}
                          onTogglePlay={() => {
                            setActiveQuoteId((prev) => (prev === quote.id ? null : quote.id));
                            onAuditionTrack?.(
                              `原声摘录 · ${quote.speaker}`,
                              `会议 ${structured.meeting_id}`,
                              durationMs,
                            );
                          }}
                        />
                      </article>
                    );
                  })}
                </div>
              </div>
            ) : null}
          </div>
        ) : (
          <p className="wb-empty-hint">
            尚未载入结构化会议纪要；输入项目或会议编号并点击上方按钮读取，或在下方执行封存与纪要生成。
          </p>
        )}
      </section>

      <section className="wb-panel" aria-label="会议封存与纪要生成流程">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">会议稿件校对、封存与内网纪要任务</h2>
            <p className="wb-section-subtitle">
              完整保留原键恢复、版本冲突校对与封存后再生成纪要的持久事务边界。
            </p>
          </div>
        </div>
        {children}
      </section>
    </div>
  );
}

export interface MeetingAssistantInspectorProps {
  structured: Contracts["MeetingStructuredMinutes"] | null;
  onJumpChapter?: (chapter: MeetingTopicChapter) => void;
}

export function MeetingAssistantInspector({
  structured,
  onJumpChapter,
}: MeetingAssistantInspectorProps) {
  return (
    <section className="wb-inspector-section" aria-label="会议结构化概览与边界说明">
      <h3 className="wb-inspector-heading">会议封存与内网纪要</h3>
      <p className="wb-empty-hint">
        封存后的会议稿支持离线结构化统计；内网文本纪要模型默认关闭，未配置时绝不回退公有云。
      </p>

      {structured ? (
        <div className="wb-inspector-summary">
          <p className="wb-mono-meta">会议：{structured.meeting_id}</p>
          <p className="wb-mono-meta">来源修订：r{structured.source_revision}</p>
          <p className="wb-mono-meta">
            决议 {structured.decisions.length} · 待办 {structured.action_items.length} · 风险{" "}
            {structured.risks.length}
          </p>
          {structured.chapters.length > 0 ? (
            <div className="wb-action-group">
              {structured.chapters.map((chapter) => (
                <button
                  key={chapter.index}
                  type="button"
                  className="wb-pill-btn"
                  onClick={() => onJumpChapter?.(chapter)}
                >
                  {formatClock(chapter.start_ms)} {chapter.title}
                </button>
              ))}
            </div>
          ) : null}
        </div>
      ) : (
        <p className="wb-empty-hint">载入归档会议后，此处展示章节索引与行动项统计。</p>
      )}
    </section>
  );
}
