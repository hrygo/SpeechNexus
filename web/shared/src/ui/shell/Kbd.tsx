export interface KbdProps {
  keys: readonly string[];
  className?: string;
}

/**
 * Cross-platform ASCII physical keycap renderer (zero platform-restricted glyphs).
 */
export function Kbd({ keys, className }: KbdProps) {
  if (keys.length === 0) return null;
  return (
    <span className={className ? `ws-kbd-group ${className}` : "ws-kbd-group"} aria-hidden="true">
      {keys.map((keyLabel, index) => (
        <kbd key={`${keyLabel}-${index}`} className="ws-kbd">
          {keyLabel}
        </kbd>
      ))}
    </span>
  );
}
