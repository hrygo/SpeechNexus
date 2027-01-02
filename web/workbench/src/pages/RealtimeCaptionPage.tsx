import {
  useCallback,
  useId,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { LiveVUMeter14 } from "@speechnexus/shared";
import {
  FloatingCaptionBand,
  type CaptionEntry,
  type CaptionSize,
} from "../components/FloatingCaptionBand";
import {
  WorkbenchResponseError,
  type Contracts,
  type WorkbenchClient,
} from "../manuscripts/workbench-client";

export type BookmarkKind = Contracts["MeetingBookmarkCreateRequest"]["kind"];

const BOOKMARK_KIND_LABELS: Record<BookmarkKind, string> = {
  highlight: "标重点",
  action_item: "记待办",
  decision: "记决议",
  risk: "标风险",
};

let keyCounter = 0;

function makeKey(prefix: string): string {
  const random =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().replaceAll("-", "")
      : `${Date.now()}-${++keyCounter}`;
  return `${prefix}-${random}`.slice(0, 64);
}

function formatMs(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export interface RealtimeCaptionPageProps {
  finalizedLine: CaptionEntry | null;
  partialLine: CaptionEntry | null;
  captionSize: CaptionSize;
  onCaptionSizeChange: (next: CaptionSize) => void;
  captionPinned: boolean;
  onCaptionPinnedChange: (next: boolean) => void;
  bookmarks: readonly Contracts["MeetingBookmark"][];
  vuLevelDb: number;
  vuActive: boolean;
  children?: ReactNode;
}

/**
 * Screen 15: Real-Time Transcription & Floating Caption Stage.
 * Hosts the live pickup status strip (LiveVUMeter14), Component 10 FloatingCaptionBand,
 * and the production RealtimeHost stream session without triggering any API requests on mount.
 */
export function RealtimeCaptionPage({
  finalizedLine,
  partialLine,
  captionSize,
  onCaptionSizeChange,
  captionPinned,
  onCaptionPinnedChange,
  bookmarks,
  vuLevelDb,
  vuActive,
  children,
}: RealtimeCaptionPageProps) {
  return (
    <div className="wb-page-stack">
      <section className="wb-panel" aria-label="实时拾音电平与悬浮字幕控制">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">实时拾音监控与悬浮字幕带</h2>
            <p className="wb-section-subtitle">
              24 kHz 本地采集与声波电平由 AudioWorklet 隔离运行；支持高对比悬浮字幕带与独立置顶窗。
            </p>
          </div>
          <div className="wb-pickup-inline">
            <span className="wb-tag-pill" data-tone={vuActive ? "pass" : undefined}>
              {vuActive ? "实时拾音就绪" : "待显式启动采集"}
            </span>
            <span className="wb-mono-meta">本场速记 {bookmarks.length} 条</span>
          </div>
        </div>

        <LiveVUMeter14
          label="实时采集 14 段电平监测"
          active={vuActive}
          initialFrame={{
            levels: [
              0.08, 0.1, 0.12, 0.1, 0.08, 0.08, 0.06, 0.06, 0.06, 0.06, 0.06, 0.06, 0.06, 0.06,
            ],
            peakDbtp: vuActive ? vuLevelDb : null,
          }}
        />

        <FloatingCaptionBand
          finalizedLine={finalizedLine}
          partialLine={partialLine}
          size={captionSize}
          onSizeChange={onCaptionSizeChange}
          pinned={captionPinned}
          onPinnedChange={onCaptionPinnedChange}
        />
      </section>

      {bookmarks.length > 0 ? (
        <section className="wb-panel" aria-label="本场会中速记时间轴">
          <div className="wb-panel-header">
            <h2 className="wb-section-title">本场会中速记时间轴</h2>
            <span className="wb-mono-meta">{bookmarks.length} 条已持久化</span>
          </div>
          <ul className="wb-bookmark-list">
            {bookmarks.map((item) => (
              <li key={item.id} className="wb-bookmark-item">
                <span className="wb-tag-pill">{BOOKMARK_KIND_LABELS[item.kind]}</span>
                <span className="wb-mono-meta">{formatMs(item.timestamp_ms)}</span>
                <span className="wb-bookmark-note">{item.note}</span>
                {item.assignee_label ? (
                  <span className="wb-mono-meta">负责人：{item.assignee_label}</span>
                ) : null}
              </li>
            ))}
          </ul>
        </section>
      ) : null}

      <section className="wb-panel" aria-label="实时转写协议控制台">
        <div className="wb-panel-header">
          <div>
            <h2 className="wb-section-title">实时会话握手与麦克风流控制</h2>
            <p className="wb-section-subtitle">
              显式创建实时会话并开启麦克风采集；切换视图时自动中止会话并释放本地采集资源。
            </p>
          </div>
        </div>
        {children}
      </section>
    </div>
  );
}

export interface RealtimeCaptionInspectorProps {
  workbench: WorkbenchClient;
  bookmarks: readonly Contracts["MeetingBookmark"][];
  onBookmarksLoaded: (items: readonly Contracts["MeetingBookmark"][]) => void;
  onBookmarkCreated: (item: Contracts["MeetingBookmark"]) => void;
  onPreviewCaption?: (entry: CaptionEntry) => void;
}

export function RealtimeCaptionInspector({
  workbench,
  bookmarks,
  onBookmarksLoaded,
  onBookmarkCreated,
  onPreviewCaption,
}: RealtimeCaptionInspectorProps) {
  const [meetingId, setMeetingId] = useState("");
  const [kind, setKind] = useState<BookmarkKind>("highlight");
  const [timestampMs, setTimestampMs] = useState(0);
  const [note, setNote] = useState("");
  const [assigneeLabel, setAssigneeLabel] = useState("");
  const [busy, setBusy] = useState(false);
  const [statusText, setStatusText] = useState<string | null>(null);
  const [errorText, setErrorText] = useState<string | null>(null);
  const lastCompositionEndRef = useRef<number | null>(null);

  const meetingInputId = useId();
  const noteInputId = useId();
  const assigneeInputId = useId();
  const timeInputId = useId();

  const canLoad = !busy && meetingId.trim().length > 0;
  const canSubmit = !busy && meetingId.trim().length > 0 && note.trim().length > 0;

  const handleLoadBookmarks = useCallback(async () => {
    // Second-layer application guard.
    if (!canLoad) return;
    setBusy(true);
    setErrorText(null);
    setStatusText(null);
    try {
      const result = await workbench.meetingBookmarks(meetingId.trim());
      onBookmarksLoaded(result.data);
      setStatusText(`已同步会议 ${meetingId.trim()} 的 ${result.data.length} 条会中速记。`);
    } catch (error) {
      setErrorText(
        error instanceof WorkbenchResponseError
          ? `读取速记失败（${error.status} · ${error.code}）：${error.message}`
          : "当前部署暂未响应会议速记接口。",
      );
    } finally {
      setBusy(false);
    }
  }, [canLoad, meetingId, onBookmarksLoaded, workbench]);

  const submitBookmark = useCallback(async () => {
    // Second-layer application guard: blocks submission even when DOM disabled attribute is removed.
    if (!canSubmit) return;
    setBusy(true);
    setErrorText(null);
    setStatusText(null);
    try {
      const body: Contracts["MeetingBookmarkCreateRequest"] = {
        kind,
        timestamp_ms: Math.max(0, Math.round(timestampMs)),
        note: note.trim(),
        ...(assigneeLabel.trim() ? { assignee_label: assigneeLabel.trim() } : {}),
      };
      const created = await workbench.createMeetingBookmark(
        meetingId.trim(),
        body,
        makeKey("bookmark"),
      );
      onBookmarkCreated(created);
      onPreviewCaption?.({
        id: created.id,
        speaker: assigneeLabel.trim() || BOOKMARK_KIND_LABELS[created.kind],
        speakerIndex: created.kind === "action_item" ? 4 : created.kind === "decision" ? 2 : 1,
        text: created.note,
        finalized: true,
        timestampLabel: formatMs(created.timestamp_ms),
      });
      setNote("");
      setStatusText(
        `已记录「${BOOKMARK_KIND_LABELS[created.kind]}」（${formatMs(created.timestamp_ms)}）。`,
      );
    } catch (error) {
      setErrorText(
        error instanceof WorkbenchResponseError
          ? `写入速记失败（${error.status} · ${error.code}）：${error.message}`
          : "无法写入会议速记，请确认会议编号与工作台服务可用。",
      );
    } finally {
      setBusy(false);
    }
  }, [
    assigneeLabel,
    canSubmit,
    kind,
    meetingId,
    note,
    onBookmarkCreated,
    onPreviewCaption,
    timestampMs,
    workbench,
  ]);

  function handleFormSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    void submitBookmark();
  }

  function handleNoteKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key !== "Enter" || event.shiftKey) return;
    event.preventDefault();
    if (event.nativeEvent.isComposing) return;
    if (
      lastCompositionEndRef.current !== null &&
      Math.abs(event.timeStamp - lastCompositionEndRef.current) < 50
    ) {
      return;
    }
    void submitBookmark();
  }

  return (
    <section className="wb-inspector-section" aria-label="会中速记夹与一键打点">
      <h3 className="wb-inspector-heading">会中速记夹与一键打点</h3>
      <p className="wb-empty-hint">
        将当前时刻的重点、待办、决议或风险绑定至归档会议；切换页面自动停止本地麦克风采集。
      </p>

      <label className="wb-field-label" htmlFor={meetingInputId}>
        目标会议编号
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
        className="wb-secondary-btn"
        disabled={!canLoad}
        onClick={() => void handleLoadBookmarks()}
      >
        读取会议速记
      </button>

      <form className="wb-bookmark-form" onSubmit={handleFormSubmit}>
        <div className="wb-action-group" role="group" aria-label="速记标记类型">
          {(["highlight", "action_item", "decision", "risk"] as const).map((entry) => (
            <button
              key={entry}
              type="button"
              className="wb-pill-btn"
              aria-pressed={kind === entry}
              onClick={() => setKind(entry)}
            >
              {BOOKMARK_KIND_LABELS[entry]}
            </button>
          ))}
        </div>

        <label className="wb-field-label" htmlFor={timeInputId}>
          时码偏移 (ms)
          <input
            id={timeInputId}
            type="number"
            min={0}
            className="wb-field-input"
            value={timestampMs}
            onChange={(event) => setTimestampMs(Number(event.target.value))}
          />
        </label>

        <label className="wb-field-label" htmlFor={assigneeInputId}>
          责任人标识（可选）
          <input
            id={assigneeInputId}
            type="text"
            className="wb-field-input"
            placeholder="例如 架构组 / 负责人标签"
            value={assigneeLabel}
            onChange={(event) => setAssigneeLabel(event.target.value)}
          />
        </label>

        <label className="wb-field-label" htmlFor={noteInputId}>
          速记正文（Enter 提交，Shift+Enter 换行）
          <textarea
            id={noteInputId}
            rows={2}
            className="wb-field-textarea"
            placeholder="输入会中重点、决议或待办事项…"
            value={note}
            onChange={(event) => setNote(event.target.value)}
            onCompositionEnd={(event) => {
              lastCompositionEndRef.current = event.timeStamp;
            }}
            onKeyDown={handleNoteKeyDown}
          />
        </label>

        <button
          type="submit"
          className="wb-voice-btn"
          disabled={!canSubmit}
          onClick={(event) => {
            event?.preventDefault?.();
            void submitBookmark();
          }}
        >
          写入会中速记
        </button>
      </form>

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

      <p className="wb-mono-meta">当前已载入速记：{bookmarks.length} 条</p>
    </section>
  );
}
