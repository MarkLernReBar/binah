// Ported from frontend/design-source/claude-export/Banner.dc.html.
import { useState, type ReactNode } from 'react';
import { DcIcon, type DcIconName } from '@/design-system/icons/DcIcon';

export type BannerTone = 'info' | 'success' | 'warn' | 'danger' | 'brand';
/**
 * `compact` is an inline notice inside a form or card: one small text line, a
 * bare glyph, and no title row when `title` is empty.
 */
export type BannerDensity = 'default' | 'compact';

export type BannerProps = {
  title?: string;
  message?: string;
  tone?: BannerTone;
  glyph?: string;
  dismissible?: boolean;
  open?: boolean;
  density?: BannerDensity;
  children?: ReactNode;
};

const toneMap: Record<
  BannerTone,
  { bg: string; bd: string; fg: string; ring: string; glyph: DcIconName }
> = {
  info: {
    bg: 'var(--rb-source-eaf1f8)',
    bd: 'var(--rb-source-d3e2f0)',
    fg: 'var(--rb-info)',
    ring: 'var(--rb-ring-callout-info)',
    glyph: 'bell',
  },
  success: {
    bg: 'var(--rb-success-soft)',
    bd: 'var(--rb-source-cde8da)',
    fg: 'var(--rb-success-text)',
    ring: 'var(--rb-ring-callout-success)',
    glyph: 'check',
  },
  warn: {
    bg: 'var(--rb-warning-soft)',
    bd: 'var(--rb-source-f0e0be)',
    fg: 'var(--rb-warning-text)',
    ring: 'var(--rb-ring-callout-warn)',
    glyph: 'alert',
  },
  danger: {
    bg: 'var(--rb-source-fbe9e4)',
    bd: 'var(--rb-source-f2d3c8)',
    fg: 'var(--rb-danger-text)',
    ring: 'var(--rb-ring-callout-danger)',
    glyph: 'alert',
  },
  brand: {
    bg: 'var(--rb-teal-soft)',
    bd: 'var(--rb-source-cfe5df)',
    fg: 'var(--rb-teal)',
    ring: 'var(--rb-ring-callout-brand)',
    glyph: 'sparkle',
  },
};

function iconName(name: string | undefined, fallback: DcIconName): DcIconName {
  const aliases: Record<string, DcIconName> = {
    alert: 'alert',
    sparkle: 'sparkle',
    sparkles: 'sparkles',
    bell: 'bell',
    check: 'check',
  };
  return name && aliases[name] ? aliases[name] : fallback;
}

export function Banner({
  title = '3 lanes dropped below target overnight',
  message = "Run readiness to refill coverage before tonight's send.",
  tone = 'warn',
  glyph,
  dismissible = true,
  open = true,
  density = 'default',
  children,
}: BannerProps) {
  const [currentOpen, setCurrentOpen] = useState(open);
  const resolvedTone = toneMap[tone] || toneMap.info;
  const resolvedGlyph = iconName(glyph, resolvedTone.glyph);

  if (!currentOpen) return null;

  if (density === 'compact') {
    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'flex-start',
          gap: 'var(--rb-space-sm)',
          paddingBlock: 'var(--rb-space-sm)',
          paddingInline: 'var(--rb-space-md)',
          borderRadius: 'var(--rb-radius-sm)',
          background: resolvedTone.bg,
          boxShadow: resolvedTone.ring,
        }}
      >
        <DcIcon
          name={resolvedGlyph}
          size={16}
          style={{ color: resolvedTone.fg, flexShrink: 0, marginTop: 'var(--rb-space-3xs)' }}
        />
        <div
          style={{
            flex: 1,
            minWidth: 0,
            fontSize: 'var(--rb-text-sm)',
            lineHeight: 'var(--rb-leading-sm)',
            color: 'var(--rb-text-body)',
            textWrap: 'pretty',
          }}
        >
          {title ? <strong style={{ color: 'var(--rb-text)' }}>{title} </strong> : null}
          {message}
        </div>
        {children ? <div style={{ flexShrink: 0 }}>{children}</div> : null}
        {dismissible ? (
          <DismissButton compact color={resolvedTone.fg} onDismiss={() => setCurrentOpen(false)} />
        ) : null}
      </div>
    );
  }

  return (
    <div
      style={{
        display: 'flex',
        alignItems: 'flex-start',
        gap: 'var(--rb-space-md)',
        padding: 'var(--rb-space-md) var(--rb-space-lg)',
        borderRadius: 'var(--rb-radius-toast)',
        background: resolvedTone.bg,
        boxShadow: resolvedTone.ring,
      }}
    >
      <span
        style={{
          width: 26,
          height: 26,
          borderRadius: 'var(--rb-radius-sm)',
          background: 'var(--rb-surface)',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          flexShrink: 0,
          marginTop: 'var(--rb-space-3xs)',
          boxShadow: resolvedTone.ring,
        }}
      >
        <DcIcon name={resolvedGlyph} size={16} style={{ color: resolvedTone.fg }} />
      </span>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div
          style={{
            fontSize: 'var(--rb-text-base)',
            fontWeight: 700,
            color: 'var(--rb-text)',
            lineHeight: 'var(--rb-leading-base)',
          }}
        >
          {title}
        </div>
        {message ? (
          <div
            style={{
              fontSize: 'var(--rb-text-sm)',
              color: 'var(--rb-muted)',
              marginTop: 'var(--rb-space-3xs)',
              lineHeight: 'var(--rb-leading-sm)',
              textWrap: 'pretty',
            }}
          >
            {message}
          </div>
        ) : null}
      </div>
      {children ? <div style={{ flexShrink: 0 }}>{children}</div> : null}
      {dismissible ? (
        <DismissButton color={resolvedTone.fg} onDismiss={() => setCurrentOpen(false)} />
      ) : null}
    </div>
  );
}

type DismissButtonProps = {
  color: string;
  /** Compact banners use a smaller glyph and the shared focus and hit-area utilities. */
  compact?: boolean;
  onDismiss: () => void;
};

function DismissButton({ color, compact = false, onDismiss }: DismissButtonProps) {
  const glyphSize = compact ? 12 : 15;
  return (
    <button
      type="button"
      aria-label="Dismiss banner"
      className={compact ? 'rb-focus-ring rb-hit rb-touch-target' : undefined}
      onClick={onDismiss}
      style={{
        width: 24,
        height: 24,
        borderRadius: 'var(--rb-radius-compact)',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        cursor: 'pointer',
        flexShrink: 0,
        border: 'none',
        background: 'transparent',
        padding: 0,
      }}
    >
      <svg
        width={glyphSize}
        height={glyphSize}
        viewBox="0 0 24 24"
        fill="none"
        aria-hidden="true"
        style={{ color, opacity: compact ? undefined : 0.7 }}
      >
        <path d="M6 6l12 12M18 6L6 18" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
      </svg>
    </button>
  );
}
