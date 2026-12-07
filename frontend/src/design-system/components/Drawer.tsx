// Ported from frontend/design-source/claude-export/Drawer.dc.html.
import {
  useCallback,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent,
  type ReactNode,
} from 'react';
import { DcIcon } from '@/design-system/icons/DcIcon';
import { useDialogFocus } from '../utils/useDialogFocus';
import { usePresence } from '../utils/usePresence';

export type DrawerProps = {
  title?: string;
  subtitle?: string;
  side?: 'right' | 'left';
  width?: number;
  contain?: boolean;
  open?: boolean;
  onClose?: () => void;
  children?: ReactNode;
  header?: ReactNode;
  footer?: ReactNode;
  contentStyle?: CSSProperties;
};

export function Drawer({
  title = 'Lane details',
  subtitle = 'Veridian Expansion Play',
  side = 'right',
  width = 420,
  contain = false,
  open = true,
  onClose,
  children,
  header,
  footer,
  contentStyle,
}: DrawerProps) {
  const [internalOpen, setInternalOpen] = useState(open !== false);
  const controlled = onClose != null;
  const visible = controlled ? open !== false : internalOpen;
  const { present, presentationState } = usePresence(visible);
  const left = side === 'left';

  const dialogRef = useRef<HTMLDivElement>(null);
  const close = useCallback(() => {
    onClose?.();
    if (!controlled) setInternalOpen(false);
  }, [controlled, onClose]);
  useDialogFocus(visible, dialogRef, close);
  const stop = (event: MouseEvent) => event.stopPropagation();

  if (!present) {
    return null;
  }

  return (
    <div
      data-testid="drawer-backdrop"
      className="rb-overlay-backdrop"
      data-presentation-state={presentationState}
      aria-hidden={!visible}
      inert={visible ? undefined : true}
      onClick={close}
      style={{
        position: contain ? 'absolute' : 'fixed',
        inset: 0,
        background: 'var(--rb-alpha-16-33-31-40)',
        display: 'flex',
        justifyContent: left ? 'flex-start' : 'flex-end',
        zIndex: 'var(--rb-layer-drawer)',
        pointerEvents: visible ? 'auto' : 'none',
      }}
    >
      <div
        ref={dialogRef}
        className="rb-drawer-panel"
        data-presentation-state={presentationState}
        data-side={side}
        role="dialog"
        aria-modal={visible ? 'true' : undefined}
        tabIndex={-1}
        aria-label={title || 'Panel'}
        onClick={stop}
        style={{
          width: `${width}px`,
          maxWidth: '100%',
          height: '100%',
          background: 'var(--rb-surface)',
          boxShadow: 'var(--rb-elev-modal)',
          borderLeft: left ? 'none' : '1px solid var(--rb-border)',
          borderRight: left ? '1px solid var(--rb-border)' : 'none',
          display: 'flex',
          flexDirection: 'column',
        }}
      >
        {header ?? (
          <div
            style={{
              display: 'flex',
              alignItems: 'flex-start',
              justifyContent: 'space-between',
              gap: 'var(--rb-space-lg)',
              padding: 'var(--rb-space-xl) var(--rb-space-xl) var(--rb-space-lg)',
              borderBottom: '1px solid var(--rb-source-f1f3f2)',
              flexShrink: 0,
            }}
          >
            <div style={{ minWidth: 0 }}>
              <h3
                style={{
                  fontSize: 'var(--rb-text-lg)',
                  lineHeight: 'var(--rb-leading-lg)',
                  fontWeight: 700,
                  color: 'var(--rb-text)',
                  margin: 0,
                  letterSpacing: '-.01em',
                }}
              >
                {title || 'Panel'}
              </h3>
              {subtitle ? (
                <p
                  style={{
                    fontSize: 'var(--rb-text-sm)',
                    color: 'var(--rb-muted)',
                    margin: 'var(--rb-space-2xs) 0 0',
                    lineHeight: 'var(--rb-leading-sm)',
                  }}
                >
                  {subtitle}
                </p>
              ) : null}
            </div>
            <button
              type="button"
              aria-label="Close drawer"
              onClick={close}
              className="rb-motion-feedback"
              style={{
                width: 32,
                height: 32,
                borderRadius: 'var(--rb-radius-control-sm)',
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                cursor: 'pointer',
                flexShrink: 0,
                transition: 'background var(--rb-motion-control) var(--rb-motion-ease)',
                background: 'transparent',
              }}
            >
              <DcIcon name="x" size={18} color="var(--rb-muted)" stroke={2} />
            </button>
          </div>
        )}
        <div
          style={{
            padding: 'var(--rb-space-xl) var(--rb-space-xl)',
            overflowY: 'auto',
            flex: 1,
            ...contentStyle,
          }}
        >
          {children}
        </div>
        {footer}
      </div>
    </div>
  );
}
