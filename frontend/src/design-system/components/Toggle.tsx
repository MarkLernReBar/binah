// Ported from frontend/design-source/claude-export/Toggle.dc.html.
import { useState, type CSSProperties } from 'react';

export type ToggleProps = {
  on?: boolean;
  accent?: string;
  onToggle?: () => void;
  label?: string;
  disabled?: boolean;
  /** `compact` draws the 28×16 reference switch inside the same button (DDR-012). */
  size?: 'default' | 'compact';
};

const TOGGLE_CLASSES = 'rb-toggle rb-motion-feedback rb-focus-ring rb-touch-target';
const THUMB_MOTION = 'transform var(--rb-motion-control) var(--rb-motion-ease)';

export function Toggle({
  on = true,
  accent = 'var(--rb-teal)',
  onToggle,
  label = 'Toggle',
  disabled = false,
  size = 'default',
}: ToggleProps) {
  const controlled = onToggle != null;
  const [internalOn, setInternalOn] = useState(on);
  const currentOn = controlled ? on : internalOn;
  const handleClick = controlled
    ? onToggle
    : () => {
        setInternalOn(!currentOn);
      };

  if (size === 'compact') {
    // The transparent button is the only hit area: 28×24 on a fine pointer, and the
    // coarse-pointer .rb-touch-target rule grows it to 44×44. The drawing never grows.
    // Geometry literals are a recorded DESIGN.md §17 deviation (DDR-012, DSD-033).
    return (
      <button
        type="button"
        role="switch"
        aria-label={label}
        aria-checked={currentOn}
        disabled={disabled}
        className={TOGGLE_CLASSES}
        onClick={handleClick}
        style={{
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          flexShrink: 0,
          boxSizing: 'border-box',
          paddingBlock: 'var(--rb-space-2xs)',
          paddingInline: 0,
          border: 'none',
          background: 'transparent',
          cursor: disabled ? 'not-allowed' : 'pointer',
        }}
      >
        <span
          aria-hidden="true"
          style={{
            display: 'block',
            flexShrink: 0,
            width: 28,
            height: 16,
            boxSizing: 'border-box',
            padding: 'var(--rb-space-3xs)',
            borderRadius: 'var(--rb-radius-full)',
            background: currentOn ? accent : 'var(--rb-source-d4dbd9)',
          }}
        >
          <span
            style={{
              width: 12,
              height: 12,
              borderRadius: 'var(--rb-radius-full)',
              background: 'var(--rb-surface)',
              boxShadow: 'var(--rb-shadow-toggle)',
              display: 'block',
              transform: `translateX(${currentOn ? 12 : 0}px)`,
              transition: THUMB_MOTION,
            }}
          />
        </span>
      </button>
    );
  }

  const trackStyle: CSSProperties = {
    width: 38,
    height: 22,
    borderRadius: 'var(--rb-radius-md)',
    padding: 'var(--rb-space-3xs)',
    cursor: disabled ? 'not-allowed' : 'pointer',
    display: 'block',
    position: 'relative',
    background: currentOn ? accent : 'var(--rb-source-d4dbd9)',
    flexShrink: 0,
    border: 'none',
    boxSizing: 'content-box',
  };

  return (
    <button
      type="button"
      role="switch"
      aria-label={label}
      aria-checked={currentOn}
      disabled={disabled}
      className={TOGGLE_CLASSES}
      onClick={handleClick}
      style={trackStyle}
    >
      <span
        style={{
          width: 18,
          height: 18,
          borderRadius: 'var(--rb-radius-full)',
          background: 'var(--rb-surface)',
          boxShadow: 'var(--rb-shadow-toggle)',
          display: 'block',
          transform: `translateX(${currentOn ? 20 : 0}px)`,
          transition: THUMB_MOTION,
        }}
      />
    </button>
  );
}
