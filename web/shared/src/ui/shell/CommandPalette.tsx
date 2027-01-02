import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Kbd } from "./Kbd";

export interface CommandItem {
  id: string;
  group: string;
  title: string;
  subtitle?: string;
  shortcut?: readonly string[];
  accent?: "structural" | "voice";
  disabled?: boolean;
  disabledReason?: string;
  onSelect: () => void;
}

export interface CommandPaletteProps {
  open: boolean;
  onClose: () => void;
  items: readonly CommandItem[];
  placeholder?: string;
}

export function CommandPalette({
  open,
  onClose,
  items,
  placeholder = "搜索页面、模型、音色或快捷操作…",
}: CommandPaletteProps) {
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const listId = useId();
  const titleId = useId();

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return items;
    return items.filter(
      (item) =>
        item.title.toLowerCase().includes(needle) ||
        item.group.toLowerCase().includes(needle) ||
        (item.subtitle?.toLowerCase().includes(needle) ?? false),
    );
  }, [items, query]);

  const boundedIndex = filtered.length === 0 ? -1 : Math.min(activeIndex, filtered.length - 1);

  useEffect(() => {
    if (!open) return;
    previousFocusRef.current =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const frame = requestAnimationFrame(() => {
      inputRef.current?.focus();
    });
    return () => {
      cancelAnimationFrame(frame);
      previousFocusRef.current?.focus();
    };
  }, [open]);

  function closePalette() {
    setQuery("");
    setActiveIndex(0);
    onClose();
  }

  function invokeItem(item: CommandItem) {
    // Application-layer guard: even if disabled attribute is stripped, never execute.
    if (item.disabled) return;
    closePalette();
    item.onSelect();
  }

  if (!open) return null;

  const grouped = new Map<string, { item: CommandItem; flatIndex: number }[]>();
  filtered.forEach((item, flatIndex) => {
    const bucket = grouped.get(item.group) ?? [];
    bucket.push({ item, flatIndex });
    grouped.set(item.group, bucket);
  });

  function handleKeyDown(event: React.KeyboardEvent<HTMLDivElement>) {
    if (event.nativeEvent.isComposing) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closePalette();
      return;
    }
    if (filtered.length === 0) return;
    if (event.key === "ArrowDown") {
      event.preventDefault();
      setActiveIndex((prev) => (prev + 1) % filtered.length);
      return;
    }
    if (event.key === "ArrowUp") {
      event.preventDefault();
      setActiveIndex((prev) => (prev - 1 + filtered.length) % filtered.length);
      return;
    }
    if (event.key === "Home") {
      event.preventDefault();
      setActiveIndex(0);
      return;
    }
    if (event.key === "End") {
      event.preventDefault();
      setActiveIndex(filtered.length - 1);
      return;
    }
    if (event.key === "Enter" && boundedIndex >= 0) {
      event.preventDefault();
      const target = filtered[boundedIndex];
      if (target) invokeItem(target);
    }
  }

  return (
    <div
      className="ws-cmd-backdrop"
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget) closePalette();
      }}
    >
      <div
        className="ws-cmd-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onKeyDown={handleKeyDown}
      >
        <div className="ws-cmd-header">
          <span id={titleId} className="ws-sr-only">
            全局命令与导航面板
          </span>
          <input
            ref={inputRef}
            type="search"
            className="ws-cmd-input"
            value={query}
            onChange={(event) => {
              setQuery(event.target.value);
              setActiveIndex(0);
            }}
            placeholder={placeholder}
            aria-label="搜索命令与导航"
            aria-controls={listId}
          />
          <button
            type="button"
            className="ws-icon-btn"
            aria-label="关闭命令面板"
            onClick={closePalette}
          >
            <Kbd keys={["Esc"]} />
          </button>
        </div>

        <div id={listId} className="ws-cmd-list" role="listbox" aria-label="匹配结果">
          {filtered.length === 0 ? (
            <p className="ws-cmd-empty">未找到匹配项，请尝试其他关键词。</p>
          ) : (
            Array.from(grouped.entries()).map(([group, entries]) => (
              <div key={group} className="ws-cmd-group" role="group" aria-label={group}>
                <div className="ws-cmd-group-label">{group}</div>
                {entries.map(({ item, flatIndex }) => {
                  const isActive = flatIndex === boundedIndex;
                  return (
                    <button
                      key={item.id}
                      type="button"
                      role="option"
                      aria-selected={isActive}
                      aria-disabled={item.disabled ? "true" : undefined}
                      disabled={Boolean(item.disabled)}
                      className="ws-cmd-item"
                      data-active={isActive ? "true" : undefined}
                      data-accent={item.accent ?? "structural"}
                      onMouseEnter={() => setActiveIndex(flatIndex)}
                      onClick={() => invokeItem(item)}
                    >
                      <span className="ws-cmd-item-copy">
                        <span className="ws-cmd-item-title">{item.title}</span>
                        {item.subtitle ? (
                          <span className="ws-cmd-item-sub">{item.subtitle}</span>
                        ) : null}
                        {item.disabled && item.disabledReason ? (
                          <span className="ws-cmd-item-reason">{item.disabledReason}</span>
                        ) : null}
                      </span>
                      {item.shortcut ? <Kbd keys={item.shortcut} /> : null}
                    </button>
                  );
                })}
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  );
}
