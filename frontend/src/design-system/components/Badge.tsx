// Ported from frontend/design-source/claude-export/Badge.dc.html.
import type { CSSProperties } from 'react';

export type BadgeTone = 'accent' | 'success' | 'warning' | 'danger' | 'info' | 'neutral';

export type BadgeProps = {
  label?: string;
  tone?: BadgeTone;
  variant?: 'tag' | 'count';
};

const toneMap: Record<BadgeTone, [string, string]> = {
  success: ['var(--rb-success-soft)', 'var(--rb-success-text)'],
  warning: ['var(--rb-warning-soft)', 'var(--rb-warning-text)'],
  danger: ['var(--rb-orange-soft)', 'var(--rb-danger-text)'],
  neutral: ['var(--rb-source-eef1f0)', 'var(--rb-muted)'],
  info: ['var(--rb-info-soft)', 'var(--rb-info)'],
  accent: ['var(--rb-teal-soft)', 'var(--rb-teal-text)'],
};

export function Badge({ label = 'Add-on', tone = 'accent', variant = 'tag' }: BadgeProps) {
  const [background, color] = toneMap[tone] || toneMap.accent;
  const count = variant === 'count';
  const style: CSSProperties = count
    ? {
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        minWidth: 18,
        height: 18,
        padding: '0 var(--rb-space-xs)',
        borderRadius: 'var(--rb-radius-control-sm)',
        fontSize: 'var(--rb-text-2xs)',
        lineHeight: 'var(--rb-leading-2xs)',
        fontWeight: 700,
        background,
        color,
        fontVariantNumeric: 'tabular-nums',
      }
    : {
        display: 'inline-flex',
        alignItems: 'center',
        maxWidth: '100%',
        boxSizing: 'border-box',
        flexShrink: 0,
        padding: 'var(--rb-space-2xs) var(--rb-space-sm)',
        borderRadius: 'var(--rb-radius-compact)',
        fontSize: 'var(--rb-text-2xs)',
        lineHeight: 'var(--rb-leading-2xs)',
        fontWeight: 600,
        letterSpacing: '.01em',
        background,
        color,
        whiteSpace: 'nowrap',
      };

  return (
    <span style={style}>
      {count ? (
        label
      ) : (
        <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', minWidth: 0 }}>{label}</span>
      )}
    </span>
  );
}
