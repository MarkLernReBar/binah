// Ported from frontend/design-source/claude-export/Modal.dc.html.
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

export type ModalProps = {
  title?: string;
  subtitle?: string;
  width?: number;
  contain?: boolean;
  open?: boolean;
  onClose?: () => void;
  children?: ReactNode;
  header?: ReactNode;
  footer?: ReactNode;
  contentStyle?: CSSProperties;
  panelStyle?: CSSProperties;
};

export function Modal({
  title = 'Archive this sequence?',
  subtitle = 'Enrolled contacts finish their current step, then stop.',
  width = 460,
  contain = false,
  open = true,
  onClose,
  children,
  header,
  footer,
  contentStyle,
  panelStyle,
}: ModalProps) {
  const [internalOpen, setInternalOpen] = useState(open !== false);
  const controlled = onClose != null;
  const visible = controlled ? open !== false : internalOpen;
  const { present, presentationState } = usePresence(visible);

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
      data-testid="modal-backdrop"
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
        alignItems: 'center',
        justifyContent: 'center',
        padding: 'var(--rb-space-xl)',
        zIndex: 'var(--rb-layer-modal)',
        pointerEvents: visible ? 'auto' : 'none',
      }}
    >
      <div
        ref={dialogRef}
        className="rb-modal-panel"
        data-presentation-state={presentationState}
        role="dialog"
        aria-modal={visible ? 'true' : undefined}
        tabIndex={-1}
        aria-label={title || 'Dialog title'}
        onClick={stop}
        style={{
          width: `${width}px`,
          maxWidth: '100%',
          background: 'var(--rb-surface)',
          borderRadius: 'var(--rb-card-radius)',
          border: '1px solid var(--rb-border)',
          boxShadow: 'var(--rb-elev-modal)',
          overflow: 'hidden',
          display: 'flex',
          flexDirection: 'column',
          maxHeight: '100%',
          ...panelStyle,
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
                {title || 'Dialog title'}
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
              aria-label="Close modal"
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
            padding: 'var(--rb-space-2xs) var(--rb-space-xl) var(--rb-space-xl)',
            overflowY: 'auto',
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
