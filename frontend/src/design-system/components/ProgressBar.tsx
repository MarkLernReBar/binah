// Ported from frontend/design-source/claude-export/ProgressBar.dc.html.
export type ProgressBarTone =
  'auto' | 'success' | 'warning' | 'danger' | 'accent' | 'info' | 'neutral';

export type ProgressBarProps = {
  value?: number;
  max?: number;
  tone?: ProgressBarTone;
  height?: number;
  /** Accessible name; defaults to "Coverage {value} of {max}". */
  label?: string;
};

const toneMap: Record<Exclude<ProgressBarTone, 'auto'>, string> = {
  success: 'var(--rb-success)',
  warning: 'var(--rb-source-d6973b)',
  danger: 'var(--rb-danger)',
  neutral: 'var(--rb-source-c2cecb)',
  accent: 'var(--rb-teal)',
  info: 'var(--rb-info)',
};

export function ProgressBar({
  value = 12,
  max = 15,
  tone = 'auto',
  height = 6,
  label,
}: ProgressBarProps) {
  const pct = Math.max(0, Math.min(100, Math.round((value / (max || 1)) * 100)));
  const resolvedTone =
    tone === 'auto' ? (pct >= 100 ? 'success' : pct >= 60 ? 'accent' : 'warning') : tone;
  const color = toneMap[resolvedTone] || toneMap.accent;
  const ariaLabel = label ?? `Coverage ${value} of ${max}`;

  return (
    <div
      role="progressbar"
      aria-label={ariaLabel}
      aria-valuenow={value}
      aria-valuemin={0}
      aria-valuemax={max}
      style={{
        width: '100%',
        height,
        borderRadius: 'var(--rb-radius-progress)',
        background: 'var(--rb-source-edf0ef)',
        overflow: 'hidden',
      }}
    >
      <div
        style={{
          width: `${pct}%`,
          height: '100%',
          borderRadius: 'var(--rb-radius-progress)',
          background: color,
        }}
      />
    </div>
  );
}
