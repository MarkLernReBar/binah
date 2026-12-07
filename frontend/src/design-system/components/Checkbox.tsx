// Ported from frontend/design-source/claude-export/Checkbox.dc.html.
import { useId, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';

export type CheckboxProps = {
  label?: string;
  description?: string;
  checked?: boolean;
  disabled?: boolean;
  onChange?: (checked: boolean) => void;
  'aria-label'?: string;
  showLabel?: boolean;
  /**
   * The mixed state (DDR-018): some, not all, of a group is selected. It shows
   * only while the box is not checked. The native input carries it, so assistive
   * technology reads "mixed"; the box draws a dash in place of the tick.
   */
  indeterminate?: boolean;
};

export function Checkbox({
  label = 'Email me on reply',
  description = '',
  checked = true,
  disabled = false,
  onChange,
  'aria-label': ariaLabel,
  showLabel = true,
  indeterminate = false,
}: CheckboxProps) {
  const id = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const [internalChecked, setInternalChecked] = useState(checked);
  const [focused, setFocused] = useState(false);
  const controlled = onChange != null;
  const currentChecked = controlled ? checked : internalChecked;
  const mixed = indeterminate && !currentChecked;
  // React has no indeterminate attribute, and a native click clears the
  // property before onChange runs, so it is set again after every render.
  useLayoutEffect(() => {
    if (inputRef.current) inputRef.current.indeterminate = mixed;
  });
  const filled = currentChecked || mixed;
  const hasDescription = showLabel && description !== '';
  const rowStyle: CSSProperties = {
    position: 'relative',
    display: 'inline-flex',
    alignItems: hasDescription ? 'flex-start' : 'center',
    gap: 'var(--rb-space-md)',
    cursor: disabled ? 'not-allowed' : 'pointer',
    opacity: disabled ? 0.5 : 1,
    userSelect: 'none',
    lineHeight: 'normal',
  };
  const boxStyle: CSSProperties = {
    width: 18,
    height: 18,
    borderRadius: 'var(--rb-radius-2xs)',
    flexShrink: 0,
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    background: filled ? 'var(--rb-teal)' : 'var(--rb-surface)',
    boxShadow: focused
      ? 'var(--rb-ring-gap), var(--rb-ring-focus-solid)'
      : filled
        ? 'none'
        : 'var(--rb-ring-control-idle)',
    transition:
      'background var(--rb-motion-control) var(--rb-motion-ease), box-shadow var(--rb-motion-control) var(--rb-motion-ease)',
    marginTop: hasDescription ? 'var(--rb-space-3xs)' : 0,
  };

  return (
    // `rb-hit` is what makes this a real target rather than an 18px drawing: the
    // label's own box is only 18px, so the shared hit-area utility expands it to
    // 40px at a fine pointer (DESIGN.md §16: pointers are at least 24px, preferably
    // 40px), while `rb-touch-target` grows it to 44px at a coarse one (§8: touch
    // targets are at least 44x44). It is a no-op for a label already wider than 40px.
    <label htmlFor={id} className="rb-checkbox rb-touch-target rb-hit" style={rowStyle}>
      <input
        ref={inputRef}
        id={id}
        type="checkbox"
        aria-label={ariaLabel ?? (!showLabel ? label : undefined)}
        checked={currentChecked}
        disabled={disabled}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onChange={event => {
          const next = event.currentTarget.checked;
          if (!controlled) setInternalChecked(next);
          onChange?.(next);
        }}
        style={{
          position: 'absolute',
          left: 0,
          top: 0,
          width: 18,
          height: 18,
          margin: 0,
          padding: 0,
          appearance: 'none',
          border: 'none',
          background: 'transparent',
          cursor: disabled ? 'not-allowed' : 'pointer',
          zIndex: 1,
        }}
      />
      <span aria-hidden="true" className="rb-motion-feedback" style={boxStyle}>
        {currentChecked ? (
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none">
            <path
              d="M5 13l4 4 10-12"
              stroke="var(--rb-surface)"
              strokeWidth="3.2"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </svg>
        ) : mixed ? (
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" data-checkbox-mark="dash">
            <path d="M6 12h12" stroke="var(--rb-surface)" strokeWidth="3.2" strokeLinecap="round" />
          </svg>
        ) : null}
      </span>
      {showLabel ? (
        <span
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--rb-space-3xs)',
            position: 'relative',
            top: -2,
          }}
        >
          <span
            style={{
              fontSize: 'var(--rb-text-sm)',
              fontWeight: 500,
              color: 'var(--rb-source-2c3a37)',
              lineHeight: 'var(--rb-leading-sm)',
            }}
          >
            {label}
          </span>
          {hasDescription ? (
            <span
              style={{
                fontSize: 'var(--rb-text-xs)',
                color: 'var(--rb-muted)',
                lineHeight: 'var(--rb-leading-xs)',
              }}
            >
              {description}
            </span>
          ) : null}
        </span>
      ) : null}
    </label>
  );
}
