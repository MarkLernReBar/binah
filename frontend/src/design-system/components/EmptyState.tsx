// Ported from frontend/design-source/claude-export/EmptyState.dc.html.
import type { ReactNode } from 'react';
import { DcIcon, type DcIconName } from '@/design-system/icons/DcIcon';

export type EmptyStateProps = {
  glyph?: DcIconName;
  title?: string;
  body?: string;
  iconBg?: string;
  iconColor?: string;
  pad?: string;
  children?: ReactNode;
};

export function EmptyState({
  glyph = 'inbox',
  title = 'Nothing here yet',
  body,
  iconBg = 'var(--rb-source-f2f6f5)',
  iconColor = 'var(--rb-source-b5c2be)',
  pad = '28px 20px',
  children,
}: EmptyStateProps) {
  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        alignItems: 'center',
        textAlign: 'center',
        gap: 'var(--rb-space-md)',
        padding: pad,
      }}
    >
      <span
        style={{
          width: 46,
          height: 46,
          borderRadius: 'var(--rb-radius-toast)',
          background: iconBg,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
        }}
      >
        <DcIcon name={glyph} size={22} style={{ color: iconColor }} />
      </span>
      <div
        role="heading"
        aria-level={2}
        style={{
          fontSize: 'var(--rb-text-base)',
          lineHeight: 'var(--rb-leading-base)',
          fontWeight: 700,
          color: 'var(--rb-text)',
        }}
      >
        {title}
      </div>
      {body ? (
        <div
          style={{
            fontSize: 'var(--rb-text-sm)',
            color: 'var(--rb-muted)',
            maxWidth: 330,
            lineHeight: 'var(--rb-leading-sm)',
            textWrap: 'pretty',
          }}
        >
          {body}
        </div>
      ) : null}
      {children ? <div style={{ marginTop: 'var(--rb-space-xs)' }}>{children}</div> : null}
    </div>
  );
}
