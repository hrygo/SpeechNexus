import { useCallback, useEffect, useId, useRef, useState } from "react";

export type CaptionSize = "standard" | "large" | "stage";

export interface CaptionEntry {
  readonly id: string;
  readonly speaker: string;
  readonly speakerIndex: 1 | 2 | 3 | 4;
  readonly text: string;
  readonly finalized: boolean;
  readonly timestampLabel?: string;
}

export interface FloatingCaptionBandProps {
  finalizedLine: CaptionEntry | null;
  partialLine: CaptionEntry | null;
  size?: CaptionSize;
  onSizeChange?: (next: CaptionSize) => void;
  pinned?: boolean;
  onPinnedChange?: (next: boolean) => void;
}

interface DocumentPiPWindow extends Window {
  document: Document;
}

interface DocumentPiPController {
  requestWindow: (options?: { width?: number; height?: number }) => Promise<DocumentPiPWindow>;
}

const SIZE_LABELS: Record<CaptionSize, string> = {
  standard: "标准",
  large: "大号",
  stage: "演讲级",
};

function getDocumentPiP(): DocumentPiPController | null {
  if (typeof window === "undefined") return null;
  const candidate = (window as Window & { documentPictureInPicture?: DocumentPiPController })
    .documentPictureInPicture;
  return candidate && typeof candidate.requestWindow === "function" ? candidate : null;
}

function renderPipContent(
  doc: Document,
  finalizedLine: CaptionEntry | null,
  partialLine: CaptionEntry | null,
  size: CaptionSize,
) {
  const root = doc.getElementById("sn-pip-root");
  if (!root) return;
  root.replaceChildren();
  root.setAttribute("data-size", size);

  const lines = [finalizedLine, partialLine].filter((item): item is CaptionEntry => item !== null);
  if (lines.length === 0) {
    const empty = doc.createElement("p");
    empty.className = "wb-caption-empty";
    empty.textContent = "等待实时转写字幕流进入…";
    root.appendChild(empty);
    return;
  }

  for (const line of lines) {
    const row = doc.createElement("div");
    row.className = line.finalized
      ? "wb-caption-line wb-caption-line-final"
      : "wb-caption-line wb-caption-line-partial";
    const speaker = doc.createElement("span");
    speaker.className = `wb-caption-speaker wb-caption-speaker-${line.speakerIndex}`;
    speaker.textContent = line.speaker;
    const text = doc.createElement("span");
    text.className = "wb-caption-text";
    text.textContent = line.text;
    row.append(speaker, text);
    root.appendChild(row);
  }
}

/**
 * Component 10: High-contrast (.nexus-caption-glass >14:1) Floating Caption Band
 * with progressive Document Picture-in-Picture support and graceful in-page fallback.
 */
export function FloatingCaptionBand({
  finalizedLine,
  partialLine,
  size = "standard",
  onSizeChange,
  pinned = false,
  onPinnedChange,
}: FloatingCaptionBandProps) {
  const [internalSize, setInternalSize] = useState<CaptionSize>(size);
  const [internalPinned, setInternalPinned] = useState(pinned);
  const [pipOpen, setPipOpen] = useState(false);
  const [pipNotice, setPipNotice] = useState<string | null>(null);
  const pipWindowRef = useRef<DocumentPiPWindow | null>(null);
  const headingId = useId();

  const activeSize = onSizeChange ? size : internalSize;
  const isPinned = onPinnedChange ? pinned : internalPinned;
  const pipSupported = getDocumentPiP() !== null;

  const setSize = useCallback(
    (next: CaptionSize) => {
      if (onSizeChange) onSizeChange(next);
      else setInternalSize(next);
    },
    [onSizeChange],
  );

  const togglePinned = useCallback(() => {
    const next = !isPinned;
    if (onPinnedChange) onPinnedChange(next);
    else setInternalPinned(next);
  }, [isPinned, onPinnedChange]);

  const closePip = useCallback(() => {
    const win = pipWindowRef.current;
    pipWindowRef.current = null;
    if (win && !win.closed) {
      try {
        win.close();
      } catch {
        // Ignore close errors on already-detached windows.
      }
    }
    setPipOpen(false);
  }, []);

  useEffect(() => {
    const win = pipWindowRef.current;
    if (win && !win.closed) {
      renderPipContent(win.document, finalizedLine, partialLine, activeSize);
    }
  }, [finalizedLine, partialLine, activeSize]);

  useEffect(() => {
    return () => {
      const win = pipWindowRef.current;
      if (win && !win.closed) {
        try {
          win.close();
        } catch {
          // Ignore teardown errors.
        }
      }
    };
  }, []);

  async function handleTogglePip() {
    if (pipOpen) {
      closePip();
      setPipNotice("已收回独立字幕窗，继续在页内字幕带显示。");
      return;
    }

    const controller = getDocumentPiP();
    if (!controller) {
      setPipNotice("当前浏览器不支持 Document Picture-in-Picture，已无缝回退为页内置顶字幕带。");
      if (!isPinned) {
        if (onPinnedChange) onPinnedChange(true);
        else setInternalPinned(true);
      }
      return;
    }

    try {
      const pipWin = await controller.requestWindow({ width: 720, height: 164 });
      pipWindowRef.current = pipWin;
      pipWin.document.title = "SpeechNexus 实时悬浮字幕";
      for (const sheet of Array.from(document.styleSheets)) {
        try {
          if (sheet.href) {
            const link = pipWin.document.createElement("link");
            link.rel = "stylesheet";
            link.href = sheet.href;
            pipWin.document.head.appendChild(link);
          } else {
            const style = pipWin.document.createElement("style");
            style.textContent = Array.from(sheet.cssRules)
              .map((rule) => rule.cssText)
              .join("\n");
            pipWin.document.head.appendChild(style);
          }
        } catch {
          // Skip unreadable cross-origin stylesheets; intranet bundles are same-origin.
        }
      }
      const container = pipWin.document.createElement("div");
      container.id = "sn-pip-root";
      container.className = "wb-caption-band wb-caption-band-pip";
      container.setAttribute("role", "region");
      container.setAttribute("aria-live", "polite");
      pipWin.document.body.appendChild(container);
      renderPipContent(pipWin.document, finalizedLine, partialLine, activeSize);

      pipWin.addEventListener("pagehide", () => {
        pipWindowRef.current = null;
        setPipOpen(false);
      });
      setPipOpen(true);
      setPipNotice("独立悬浮字幕窗已弹出，可在跨应用演示时保持置顶。");
    } catch {
      setPipNotice("未能弹出独立字幕窗，已回退为页内置顶字幕带。");
      if (!isPinned) {
        if (onPinnedChange) onPinnedChange(true);
        else setInternalPinned(true);
      }
    }
  }

  return (
    <section
      className="wb-caption-band"
      data-size={activeSize}
      data-pinned={isPinned ? "true" : "false"}
      aria-labelledby={headingId}
    >
      <div className="wb-caption-band-bar">
        <div className="wb-caption-band-title">
          <span className="wb-caption-dot" aria-hidden="true" />
          <h3 id={headingId} className="wb-caption-heading">
            高对比实时悬浮字幕带
          </h3>
          <span className="wb-caption-badge">
            {pipOpen ? "独立置顶窗中" : isPinned ? "页内置顶模式" : "页内预览模式"}
          </span>
        </div>

        <div className="wb-caption-controls" role="toolbar" aria-label="悬浮字幕显示控制">
          <div className="wb-caption-size-group" role="group" aria-label="字幕字号档位">
            {(["standard", "large", "stage"] as const).map((tier) => (
              <button
                key={tier}
                type="button"
                className="wb-caption-btn"
                aria-pressed={activeSize === tier}
                onClick={() => setSize(tier)}
              >
                {SIZE_LABELS[tier]}
              </button>
            ))}
          </div>
          <button
            type="button"
            className="wb-caption-btn"
            aria-pressed={isPinned}
            onClick={togglePinned}
          >
            {isPinned ? "取消页内置顶" : "页内置顶"}
          </button>
          <button
            type="button"
            className="wb-caption-btn wb-caption-btn-accent"
            aria-pressed={pipOpen}
            onClick={() => void handleTogglePip()}
          >
            {pipOpen ? "收回独立字幕窗" : pipSupported ? "弹出独立字幕窗" : "尝试弹出独立窗"}
          </button>
        </div>
      </div>

      <div
        className="wb-caption-lines"
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
        aria-label="实时双行字幕内容"
      >
        {finalizedLine ? (
          <p className="wb-caption-line wb-caption-line-final">
            <span className={`wb-caption-speaker wb-caption-speaker-${finalizedLine.speakerIndex}`}>
              {finalizedLine.speaker}
            </span>
            <span className="wb-caption-text">{finalizedLine.text}</span>
            {finalizedLine.timestampLabel ? (
              <span className="wb-caption-time">{finalizedLine.timestampLabel}</span>
            ) : null}
          </p>
        ) : null}

        {partialLine ? (
          <p className="wb-caption-line wb-caption-line-partial">
            <span className={`wb-caption-speaker wb-caption-speaker-${partialLine.speakerIndex}`}>
              {partialLine.speaker}
            </span>
            <span className="wb-caption-text">{partialLine.text}</span>
            <span className="wb-caption-streaming-tag">流式识别中</span>
          </p>
        ) : null}

        {!finalizedLine && !partialLine ? (
          <p className="wb-caption-empty">
            等待实时转写字幕进入；启动下方实时转写会话后，此处实时呈现双行高对比定稿与流式字幕。
          </p>
        ) : null}
      </div>

      {pipNotice ? (
        <p className="wb-caption-notice" role="status">
          {pipNotice}
        </p>
      ) : null}
    </section>
  );
}
