import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef } from "react";

export interface LiveVUFrame {
  readonly levels: readonly number[];
  readonly peakDbtp: number | null;
  readonly snrDb?: number | null;
  readonly clipped?: boolean;
}

export interface LiveVUMeterHandle {
  pushFrame: (frame: LiveVUFrame) => void;
  reset: () => void;
}

export interface LiveVUMeter14Props {
  label?: string;
  active?: boolean;
  initialFrame?: LiveVUFrame;
  port?: Pick<MessagePort, "addEventListener" | "removeEventListener"> | null;
}

const BAR_COUNT = 14;
const BAR_INDICES = Array.from({ length: BAR_COUNT }, (_, idx) => idx);

function zoneForBar(index: number): "safe" | "high" | "clip" {
  if (index >= 12) return "clip";
  if (index >= 10) return "high";
  return "safe";
}

function clampLevel(raw: number | undefined): number {
  if (raw === undefined || !Number.isFinite(raw)) return 0.06;
  return Math.max(0.06, Math.min(1, raw));
}

function formatReadout(frame: LiveVUFrame): string {
  const peakText =
    frame.peakDbtp === null || !Number.isFinite(frame.peakDbtp)
      ? "— dBTP"
      : `${frame.peakDbtp.toFixed(1)} dBTP`;
  const snrText =
    frame.snrDb !== undefined && frame.snrDb !== null && Number.isFinite(frame.snrDb)
      ? ` · SNR ${frame.snrDb.toFixed(1)} dB`
      : "";
  return `${peakText}${snrText}${frame.clipped ? " · 削波警告" : ""}`;
}

/**
 * Shared Component 04: 14-bar real-time pickup VU meter with AudioWorklet/imperative
 * ref hot path. Mutates DOM bar transforms directly without React re-renders per frame.
 */
export const LiveVUMeter14 = forwardRef<LiveVUMeterHandle, LiveVUMeter14Props>(
  function LiveVUMeter14({ label = "实时拾音电平", active = false, initialFrame, port }, ref) {
    const rootRef = useRef<HTMLDivElement>(null);
    const barRefs = useRef<(HTMLSpanElement | null)[]>([]);
    const readoutRef = useRef<HTMLSpanElement>(null);
    const lastAriaUpdateRef = useRef(0);

    const applyFrameToDom = useCallback(
      (frame: LiveVUFrame) => {
        for (let i = 0; i < BAR_COUNT; i++) {
          const el = barRefs.current[i];
          if (el) {
            const scale = clampLevel(frame.levels[i]);
            el.style.transform = `scaleY(${scale.toFixed(3)})`;
          }
        }
        const summary = formatReadout(frame);
        if (readoutRef.current) {
          readoutRef.current.textContent = summary;
        }
        const root = rootRef.current;
        if (root) {
          if (frame.clipped) {
            root.dataset.clipped = "true";
          } else {
            delete root.dataset.clipped;
          }
          const now = Date.now();
          if (now - lastAriaUpdateRef.current >= 250 || frame.clipped) {
            lastAriaUpdateRef.current = now;
            root.setAttribute("aria-valuetext", `${label}：${summary}`);
          }
        }
      },
      [label],
    );

    const reset = useCallback(() => {
      applyFrameToDom({ levels: [], peakDbtp: null, snrDb: null, clipped: false });
    }, [applyFrameToDom]);

    useImperativeHandle(
      ref,
      () => ({
        pushFrame: applyFrameToDom,
        reset,
      }),
      [applyFrameToDom, reset],
    );

    useEffect(() => {
      if (initialFrame) {
        applyFrameToDom(initialFrame);
      } else {
        reset();
      }
    }, [initialFrame, applyFrameToDom, reset]);

    useEffect(() => {
      if (!port) return;
      const listener = (event: MessageEvent<unknown>) => {
        const data = event.data as Partial<LiveVUFrame> | null;
        if (!data || !Array.isArray(data.levels)) return;
        applyFrameToDom({
          levels: data.levels,
          peakDbtp: typeof data.peakDbtp === "number" ? data.peakDbtp : null,
          snrDb: typeof data.snrDb === "number" ? data.snrDb : null,
          clipped: Boolean(data.clipped),
        });
      };
      port.addEventListener("message", listener as EventListener);
      return () => port.removeEventListener("message", listener as EventListener);
    }, [port, applyFrameToDom]);

    return (
      <div
        ref={rootRef}
        className="ws-vu-meter"
        role="meter"
        aria-label={label}
        aria-valuemin={-60}
        aria-valuemax={0}
        aria-valuenow={initialFrame?.peakDbtp ?? -60}
        aria-valuetext={`${label}：${initialFrame ? formatReadout(initialFrame) : "待机静默"}`}
        data-active={active ? "true" : "false"}
      >
        <span className="ws-vu-status-dot" aria-hidden="true" />
        <span className="ws-vu-label">{active ? "拾音中" : "拾音待机"}</span>
        <div className="ws-vu-bars" aria-hidden="true">
          {BAR_INDICES.map((index) => (
            <span key={index} className="ws-vu-bar-slot">
              <span
                ref={(node) => {
                  barRefs.current[index] = node;
                }}
                className="ws-vu-bar-fill"
                data-zone={zoneForBar(index)}
              />
            </span>
          ))}
        </div>
        <span ref={readoutRef} className="ws-vu-readout">
          {initialFrame ? formatReadout(initialFrame) : "— dBTP"}
        </span>
      </div>
    );
  },
);
