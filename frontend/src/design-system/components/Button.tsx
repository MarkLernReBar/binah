// Ported from frontend/design-source/claude-export/Button.dc.html.
import { forwardRef, type ButtonHTMLAttributes, type CSSProperties, type ReactNode } from 'react';
import { DcIcon, type DcIconName } from '../icons/DcIcon';

export type ButtonProps = Omit<
  ButtonHTMLAttributes<HTMLButtonElement>,
  'children' | 'style' | 'color'
> & {
  label?: string;
  children?: ReactNode;
  variant?: 'primary' | 'secondary' | 'ghost' | 'danger';
  size?: 'sm' | 'md';
  icon?: 'none' | DcIconName;
  accent?: string;
  layout?: 'default' | 'surface' | 'unstyled';
  contentLayout?: 'inherit' | 'inline';
  status?: 'idle' | 'loading' | 'success';
  style?: CSSProperties;
  'data-testid'?: string;
};

function variantStyle(variant: NonNullable<ButtonProps['variant']>, accent: string): CSSProperties {
  const styles: Record<NonNullable<ButtonProps['variant']>, CSSProperties> = {
    primary: { background: accent, color: 'var(--rb-surface)', boxShadow: 'none' },
    secondary: {
      background: 'var(--rb-surface)',
      color: accent,
      boxShadow: 'var(--rb-shadow-button)',
    },
    ghost: { background: 'transparent', color: 'var(--rb-text-body)', boxShadow: 'none' },
    danger: {
      background: 'var(--rb-orange-soft)',
      color: 'var(--rb-danger-text)',
      boxShadow: 'var(--rb-shadow-button-2)',
    },
  };
  return styles[variant] || styles.primary;
}

function ButtonIcon({ icon }: { icon: NonNullable<ButtonProps['icon']> }) {
  if (icon === 'plus') {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path d="M12 5v14M5 12h14" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
      </svg>
    );
  }
  if (icon === 'refresh') {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path
          d="M4 12a8 8 0 018-8c2.5 0 4.7 1.1 6.2 2.9M20 12a8 8 0 01-8 8c-2.5 0-4.7-1.1-6.2-2.9"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
        />
        <path
          d="M18 3v4h-4M6 21v-4h4"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (icon === 'check') {
    return (
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path
          d="M5 12l4.5 4.5L19 7"
          stroke="currentColor"
          strokeWidth="2.3"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (icon === 'arrow') {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" aria-hidden="true">
        <path
          d="M5 12h13M12 6l6 6-6 6"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
        />
      </svg>
    );
  }
  if (icon === 'none') return null;
  return <DcIcon name={icon} size={16} />;
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  {
    label = 'Button',
    children,
    variant = 'primary',
    size = 'md',
    icon = 'plus',
    accent = 'var(--rb-teal)',
    onClick,
    disabled = false,
    type = 'button',
    'aria-label': ariaLabel,
    'data-testid': dataTestId,
    className,
    style,
    layout = 'default',
    contentLayout = 'inherit',
    status = 'idle',
    ...nativeProps
  }: ButtonProps,
  ref
) {
  const sm = size === 'sm';
  const isLoading = status === 'loading';
  const isDisabled = disabled || isLoading;
  const interactionClassName = [
    layout === 'surface' ? 'rb-interactive-surface' : 'rb-button rb-interactive',
    'rb-focus-ring rb-touch-target',
    className,
  ]
    .filter(Boolean)
    .join(' ');

  if (layout === 'unstyled') {
    return (
      <button
        ref={ref}
        {...nativeProps}
        type={type}
        disabled={isDisabled}
        aria-busy={isLoading || undefined}
        data-state={status}
        aria-label={ariaLabel}
        data-testid={dataTestId}
        className={className}
        onClick={onClick}
        style={style}
      >
        {children ?? label}
      </button>
    );
  }

  if (layout === 'surface') {
    return (
      <button
        ref={ref}
        {...nativeProps}
        type={type}
        disabled={isDisabled}
        aria-busy={isLoading || undefined}
        data-state={status}
        aria-label={ariaLabel}
        data-testid={dataTestId}
        className={interactionClassName}
        onClick={onClick}
        style={{
          margin: 0,
          padding: 0,
          border: 0,
          background: 'transparent',
          color: 'inherit',
          font: 'inherit',
          textAlign: 'inherit',
          cursor: isDisabled ? 'not-allowed' : 'pointer',
          ...(contentLayout === 'inline'
            ? {
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                gap: 'var(--rb-space-xs)',
                whiteSpace: 'nowrap',
              }
            : null),
          ...style,
        }}
      >
        {children ?? label}
      </button>
    );
  }

  return (
    <button
      ref={ref}
      {...nativeProps}
      type={type}
      disabled={isDisabled}
      aria-busy={isLoading || undefined}
      data-state={status}
      aria-label={ariaLabel}
      data-testid={dataTestId}
      className={interactionClassName}
      onClick={onClick}
      style={
        {
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          gap: 8,
          height: sm ? 32 : 40,
          padding: sm ? '0 13px' : '0 18px',
          borderRadius: sm ? 'var(--rb-radius-control-sm)' : 'var(--rb-radius-field)',
          border: 'none',
          cursor: isDisabled ? 'not-allowed' : 'pointer',
          opacity: isDisabled && !isLoading ? 0.58 : 1,
          fontFamily: 'inherit',
          fontSize: sm ? 12.5 : 13.5,
          fontWeight: 600,
          whiteSpace: 'nowrap',
          ...variantStyle(variant, accent),
          ...style,
        } as CSSProperties
      }
    >
      {isLoading ? (
        <span className="rb-button-spinner" aria-hidden="true" />
      ) : (
        <ButtonIcon icon={status === 'success' ? 'check' : icon} />
      )}
      <span>{children ?? label}</span>
    </button>
  );
});
