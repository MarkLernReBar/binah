// Ported from frontend/design-source/claude-export/Pill.dc.html.
import type { CSSProperties } from 'react';
import type { BadgeTone } from './Badge';

export type PillProps = {
  label?: string;
  tone?: Exclude<BadgeTone, 'neutral'> | 'neutral';
  dot?: boolean;
  size?: 'sm' | 'md';
};

const toneMap: Record<NonNullable<PillProps['tone']>, [string, string]> = {
  success: ['var(--rb-success-soft)', 'var(--rb-success-text)'],
  warning: ['var(--rb-warning-soft)', 'var(--rb-warning-text)'],
  danger: ['var(--rb-orange-soft)', 'var(--rb-danger-text)'],
  neutral: ['var(--rb-source-eef1f0)', 'var(--rb-muted)'],
  info: ['var(--rb-info-soft)', 'var(--rb-info)'],
  accent: ['var(--rb-teal-soft)', 'var(--rb-teal-text)'],
};

export function Pill({ label = 'Label', tone = 'neutral', dot = false, size = 'md' }: PillProps) {
  const [background, color] = toneMap[tone] || toneMap.neutral;
  const sm = size === 'sm';
  const pillStyle: CSSProperties = {
    display: 'inline-flex',
    alignItems: 'center',
    gap: 'var(--rb-space-xs)',
    padding: sm
      ? 'var(--rb-space-2xs) var(--rb-space-sm)'
      : 'var(--rb-space-2xs) var(--rb-space-md)',
    borderRadius: 'var(--rb-radius-sm)',
    fontSize: sm ? 'var(--rb-text-2xs)' : 'var(--rb-text-xs)',
    fontWeight: 600,
    lineHeight: sm ? 'var(--rb-leading-2xs)' : 'var(--rb-leading-xs)',
    background,
    color,
    whiteSpace: 'nowrap',
  };

  return (
    <span style={pillStyle}>
      {dot ? (
        <span
          style={{
            width: 6,
            height: 6,
            borderRadius: 'var(--rb-radius-full)',
            background: color,
            flexShrink: 0,
          }}
        />
      ) : null}
      <span>{label}</span>
    </span>
  );
}
