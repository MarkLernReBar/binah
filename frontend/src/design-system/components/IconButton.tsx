// Ported from frontend/design-source/claude-export/IconButton.dc.html.
import { DcIcon, type DcIconName } from '../icons/DcIcon';
import type { ButtonHTMLAttributes, CSSProperties, MouseEventHandler } from 'react';

export type IconButtonIcon = 'bell' | 'close' | 'history' | 'search' | 'more' | 'check';
export type IconButtonVariant = 'default' | 'ghost' | 'danger';

export type IconButtonProps = {
  icon?: IconButtonIcon;
  variant?: IconButtonVariant;
  size?: number;
  label?: string;
  onClick?: MouseEventHandler<HTMLButtonElement>;
  disabled?: boolean;
  type?: ButtonHTMLAttributes<HTMLButtonElement>['type'];
  'data-testid'?: string;
  className?: string;
  style?: CSSProperties;
};

const variantStyles = {
  default: {
    background: 'var(--rb-surface)',
    color: 'var(--rb-muted)',
    boxShadow: 'var(--rb-ring-control), var(--rb-elev-raised)',
  },
  ghost: {
    background: 'transparent',
    color: 'var(--rb-muted)',
    boxShadow: 'none',
  },
  danger: {
    background: 'var(--rb-surface)',
    color: 'var(--rb-muted)',
    boxShadow: 'var(--rb-ring-icon-button-2)',
  },
} as const;

const iconName: Record<IconButtonIcon, DcIconName> = {
  bell: 'bell',
  close: 'close',
  history: 'history',
  search: 'research',
  more: 'more',
  check: 'check',
};

export function IconButton({
  icon = 'bell',
  variant = 'default',
  size = 40,
  label,
  onClick,
  disabled = false,
  type = 'button',
  'data-testid': dataTestId,
  className,
  style,
}: IconButtonProps) {
  return (
    <button
      type={type}
      aria-label={label || icon}
      data-testid={dataTestId}
      className={['rb-icon-button rb-interactive rb-focus-ring rb-touch-target', className]
        .filter(Boolean)
        .join(' ')}
      disabled={disabled}
      onClick={onClick}
      style={{
        width: size,
        height: size,
        borderRadius: Math.round(size * 0.27),
        border: 'none',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        cursor: disabled ? 'not-allowed' : 'pointer',
        opacity: disabled ? 0.58 : 1,
        flexShrink: 0,
        ...variantStyles[variant],
        ...style,
      }}
    >
      <DcIcon name={iconName[icon]} size={18} />
    </button>
  );
}
