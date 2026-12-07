// Ported from frontend/design-source/claude-export/Chip.dc.html.
import { useState, type CSSProperties } from 'react';
import { DcIcon } from '../icons/DcIcon';

export type ChipProps = {
  label?: string;
  /**
   * Toggle state. Passing it makes the chip a toggle. An uncontrolled chip (no onClick)
   * is a toggle too. An action chip (onClick without selected) is neither.
   */
  selected?: boolean;
  accent?: string;
  onClick?: () => void;
  /**
   * Removes the chip. The dismiss control renders inside the chip's own box, so the label and the
   * × share one height and one baseline (sweep: Aria suggestions). Pairs with an action chip.
   */
  onDismiss?: () => void;
  /** The dismiss control's accessible name. Defaults to `Dismiss <label>`. */
  dismissLabel?: string;
  /** Test id on the dismiss control. */
  dismissTestId?: string;
  disabled?: boolean;
  disabledReason?: string;
  style?: CSSProperties;
};

export function Chip({
  label = 'Chip',
  selected,
  accent = 'var(--rb-teal)',
  onClick,
  onDismiss,
  dismissLabel,
  dismissTestId,
  disabled = false,
  disabledReason,
  style,
}: ChipProps) {
  const [localSelected, setLocalSelected] = useState(selected ?? false);
  const controlled = onClick != null;
  // The toggle rule: aria-pressed is rendered iff selected !== undefined || onClick === undefined.
  const toggle = selected !== undefined || onClick === undefined;
  const active = controlled ? (selected ?? false) : localSelected;

  function handleClick() {
    if (disabled) return;
    if (controlled) {
      onClick();
      return;
    }
    setLocalSelected(value => !value);
  }

  if (onDismiss) {
    // The removable form: two sibling buttons in one box that carries the chip's surface. The
    // label is the action; the dismiss control fills the box's height and never extends it.
    return (
      <span
        className="rb-chip-removable rb-type-micro"
        style={{
          display: 'inline-flex',
          alignItems: 'stretch',
          maxWidth: '100%',
          borderRadius: 'var(--rb-radius-control-sm)',
          background: 'var(--rb-surface)',
          boxShadow: 'var(--rb-ring-control)',
          color: 'var(--rb-text-body)',
          ...style,
        }}
      >
        <button
          type="button"
          disabled={disabled}
          aria-disabled={disabled || undefined}
          title={disabled ? disabledReason : undefined}
          onClick={handleClick}
          className="rb-interactive rb-focus-ring"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            minWidth: 0,
            paddingBlock: 'var(--rb-space-sm)',
            paddingInlineStart: 'var(--rb-space-md)',
            paddingInlineEnd: 'var(--rb-space-xs)',
            border: 0,
            borderRadius: 'inherit',
            background: 'transparent',
            color: 'inherit',
            font: 'inherit',
            whiteSpace: 'nowrap',
            cursor: disabled ? 'not-allowed' : 'pointer',
          }}
        >
          {label}
        </button>
        <button
          type="button"
          data-testid={dismissTestId}
          aria-label={dismissLabel ?? `Dismiss ${label}`}
          onClick={onDismiss}
          className="rb-focus-ring"
          style={{
            display: 'inline-flex',
            alignItems: 'center',
            alignSelf: 'stretch',
            paddingInline: 'var(--rb-space-xs)',
            border: 0,
            borderRadius: 'inherit',
            background: 'transparent',
            color: 'var(--rb-muted)',
            cursor: 'pointer',
          }}
        >
          <DcIcon name="x" size={14} />
        </button>
      </span>
    );
  }

  return (
    <button
      type="button"
      aria-pressed={toggle ? active : undefined}
      aria-disabled={disabled || undefined}
      title={disabled ? disabledReason : undefined}
      onClick={handleClick}
      className="rb-type-micro rb-interactive rb-focus-ring rb-touch-target"
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        paddingBlock: 'var(--rb-space-sm)',
        paddingInline: 'var(--rb-space-md)',
        borderRadius: 'var(--rb-radius-control-sm)',
        cursor: disabled ? 'not-allowed' : 'pointer',
        whiteSpace: 'nowrap',
        background: disabled
          ? 'var(--rb-surface-muted)'
          : active
            ? 'var(--rb-teal-soft)'
            : 'var(--rb-surface)',
        color: disabled ? 'var(--rb-muted)' : active ? accent : 'var(--rb-muted)',
        boxShadow: active && !disabled ? 'none' : 'var(--rb-ring-control)',
        ...style,
      }}
    >
      {label}
    </button>
  );
}
