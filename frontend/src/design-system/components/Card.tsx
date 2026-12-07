// Ported from frontend/design-source/claude-export/Card.dc.html.
import type { CSSProperties, ReactNode } from 'react';

export type CardProps = {
  tone?: 'white' | 'inset';
  radius?: number;
  pad?: string;
  children?: ReactNode;
  style?: CSSProperties;
};

export function Card({
  tone = 'white',
  radius = 18,
  pad = '22px 24px',
  children,
  style: styleOverride,
}: CardProps) {
  const inset = tone === 'inset';
  const style: CSSProperties = {
    background: inset ? 'var(--rb-source-fafbfa)' : 'var(--rb-surface)',
    borderRadius: `${radius}px`,
    padding: pad,
    boxShadow: inset ? 'var(--rb-ring-card)' : 'var(--rb-ring-card), var(--rb-elev-raised)',
    minWidth: 0,
    boxSizing: 'border-box',
    ...styleOverride,
  };

  return <div style={style}>{children}</div>;
}
