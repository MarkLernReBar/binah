// Ported from frontend/design-source/claude-export/Select.dc.html.
import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactNode,
} from 'react';
import { createPortal } from 'react-dom';

/**
 * `hint` is a lighter note shown beside the label in the open menu only, never in the control.
 * `leading` is a decorative node (a status dot) shown before the label in the menu and, for
 * the chosen option, in the control. It is hidden from assistive technology, so the label
 * alone names the option.
 */
export type SelectOption =
  | string
  | { label: string; value: string; hint?: string; leading?: ReactNode };

export type SelectProps = {
  options?: SelectOption[];
  value?: string;
  placeholder?: string;
  width?: number;
  onChange?: (value: string) => void;
  disabled?: boolean;
  'aria-label'?: string;
  /**
   * Render the menu over the page, not inside the control's box: for a Select in a
   * scrolling container (a table that scrolls sideways) that would clip it. The menu is
   * at least as wide as the control, grows to fit its longest option, and opens upward
   * when the viewport has no room below.
   */
  floating?: boolean;
  /** Control height: 'md' is 40px (default); 'sm' is 36px, for dense filter bars. */
  size?: 'md' | 'sm';
};

/** Room kept between a floating menu and the viewport's edges. */
const FLOATING_GAP = 8;

function normalizeOption(option: SelectOption): Exclude<SelectOption, string> {
  return typeof option === 'string' ? { label: option, value: option } : option;
}

function Leading({ node }: { node: ReactNode }) {
  return (
    <span aria-hidden="true" style={{ display: 'inline-flex', flexShrink: 0 }}>
      {node}
    </span>
  );
}

export function Select({
  options = ['Cold outreach', 'Warm follow-up', 'Nurture', 'Win-back'],
  value,
  placeholder = 'Select a sequence type',
  width = 0,
  onChange,
  disabled = false,
  'aria-label': ariaLabel,
  floating = false,
  size = 'md',
}: SelectProps) {
  const rootRef = useRef<HTMLDivElement | null>(null);
  const menuRef = useRef<HTMLDivElement | null>(null);
  const [place, setPlace] = useState<CSSProperties | null>(null);
  const selectId = useId().replaceAll(':', '');
  const listboxId = `dc-select-menu-${selectId}`;
  const [open, setOpen] = useState(false);
  const [internalValue, setInternalValue] = useState(value ?? '');
  const selectedValue = value ?? internalValue;
  const [activeIndex, setActiveIndex] = useState(0);
  const normalizedOptions = options.length ? options.map(normalizeOption) : [];
  const selected = normalizedOptions.find(option => option.value === selectedValue);
  const selectOption = (index: number) => {
    const option = normalizedOptions[index];
    if (!option) return;
    if (value === undefined) setInternalValue(option.value);
    onChange?.(option.value);
    setOpen(false);
  };
  const openAt = (index: number) => {
    setOpen(true);
    setActiveIndex(Math.max(0, Math.min(normalizedOptions.length - 1, index)));
  };

  useEffect(() => {
    function handleDocumentMouseDown(event: MouseEvent) {
      const target = event.target as Node;
      if (
        open &&
        rootRef.current &&
        !rootRef.current.contains(target) &&
        !menuRef.current?.contains(target)
      ) {
        setOpen(false);
      }
    }

    document.addEventListener('mousedown', handleDocumentMouseDown, true);
    return () => document.removeEventListener('mousedown', handleDocumentMouseDown, true);
  }, [open]);

  // a floating menu follows its control; a scroll or resize elsewhere closes it
  useLayoutEffect(() => {
    if (!open || !floating) return;
    function position() {
      const rect = rootRef.current?.getBoundingClientRect();
      if (!rect) return;
      const below = window.innerHeight - rect.bottom - FLOATING_GAP;
      const above = rect.top - FLOATING_GAP;
      const up = below < 200 && above > below;
      const left = Math.max(
        FLOATING_GAP,
        Math.min(rect.left, window.innerWidth - FLOATING_GAP - rect.width)
      );
      setPlace({
        position: 'fixed',
        left,
        minWidth: rect.width,
        maxWidth: Math.max(rect.width, window.innerWidth - left - FLOATING_GAP),
        width: 'max-content',
        maxHeight: Math.max(120, Math.min(260, up ? above - 6 : below - 6)),
        ...(up
          ? { top: 'auto', bottom: window.innerHeight - rect.top + 6 }
          : { top: rect.bottom + 6 }),
        right: 'auto',
      });
    }
    function close(event: Event) {
      if (menuRef.current?.contains(event.target as Node)) return;
      setOpen(false);
    }
    position();
    window.addEventListener('resize', close);
    window.addEventListener('scroll', close, true);
    return () => {
      window.removeEventListener('resize', close);
      window.removeEventListener('scroll', close, true);
    };
  }, [open, floating]);

  const buttonStyle: CSSProperties = {
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: 'var(--rb-space-md)',
    height: 40,
    padding: '0 var(--rb-space-md)',
    border: '1px solid var(--rb-border)',
    borderRadius: 'var(--rb-radius-field)',
    background: 'var(--rb-surface)',
    cursor: disabled ? 'not-allowed' : 'pointer',
    opacity: disabled ? 0.58 : 1,
    transition: 'border-color var(--rb-motion-control) var(--rb-motion-ease)',
    boxSizing: 'border-box',
  };

  const menuStyle: CSSProperties = {
    position: 'absolute',
    top: 46,
    left: 0,
    right: 0,
    background: 'var(--rb-surface)',
    borderRadius: 'var(--rb-radius-panel)',
    border: '1px solid var(--rb-border)',
    boxShadow: 'var(--rb-elev-overlay)',
    padding: 'var(--rb-space-xs)',
    zIndex: 40,
    maxHeight: 260,
    overflowY: 'auto',
    ...(floating
      ? { zIndex: 1000, whiteSpace: 'nowrap', ...(place ?? { visibility: 'hidden' }) }
      : {}),
  };

  return (
    <div
      ref={rootRef}
      data-select="1"
      style={{ position: 'relative', width: width ? `${width}px` : '100%' }}
    >
      <div
        role="combobox"
        className="rb-select-trigger rb-interactive-surface rb-focus-ring rb-touch-target rb-motion-feedback"
        aria-label={ariaLabel}
        aria-disabled={disabled}
        aria-expanded={open}
        aria-controls={listboxId}
        aria-activedescendant={open ? `${listboxId}-option-${activeIndex}` : undefined}
        tabIndex={disabled ? -1 : 0}
        onClick={event => {
          event.stopPropagation();
          if (disabled) return;
          setOpen(!open);
        }}
        onKeyDown={event => {
          if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
            if (disabled) return;
            event.preventDefault();
            if (!open) openAt(event.key === 'ArrowDown' ? 0 : normalizedOptions.length - 1);
            else
              setActiveIndex(current =>
                Math.max(
                  0,
                  Math.min(
                    normalizedOptions.length - 1,
                    current + (event.key === 'ArrowDown' ? 1 : -1)
                  )
                )
              );
          } else if (event.key === 'Home' || event.key === 'End') {
            if (!open || disabled) return;
            event.preventDefault();
            setActiveIndex(event.key === 'Home' ? 0 : normalizedOptions.length - 1);
          } else if (event.key === 'Enter' || event.key === ' ') {
            if (disabled) return;
            event.preventDefault();
            if (open) selectOption(activeIndex);
            else
              openAt(
                Math.max(
                  0,
                  normalizedOptions.findIndex(option => option.value === selectedValue)
                )
              );
          }
          if (event.key === 'Escape' && open) {
            event.preventDefault();
            event.stopPropagation();
            setOpen(false);
          }
        }}
        style={size === 'sm' ? { ...buttonStyle, height: 36 } : buttonStyle}
      >
        <span
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 'var(--rb-space-sm)',
            minWidth: 0,
          }}
        >
          {selected?.leading ? <Leading node={selected.leading} /> : null}
          <span
            style={{
              fontSize: 'var(--rb-text-sm)',
              lineHeight: 'var(--rb-leading-sm)',
              fontWeight: 500,
              color: selected ? 'var(--rb-text)' : 'var(--rb-muted)',
              whiteSpace: 'nowrap',
              overflow: 'hidden',
              textOverflow: 'ellipsis',
            }}
          >
            {selected ? selected.label : placeholder}
          </span>
        </span>
        <svg
          width="15"
          height="15"
          viewBox="0 0 24 24"
          fill="none"
          aria-hidden="true"
          style={{
            color: 'var(--rb-muted)',
            flexShrink: 0,
            transition: 'transform var(--rb-motion-control) var(--rb-motion-ease)',
            transform: open ? 'rotate(180deg)' : 'none',
          }}
        >
          <path
            d="M7 10l5 5 5-5"
            stroke="currentColor"
            strokeWidth="2"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </div>
      {open ? (
        <FloatingLayer floating={floating}>
          <div
            id={listboxId}
            role="listbox"
            style={size === 'sm' && !floating ? { ...menuStyle, top: 42 } : menuStyle}
            ref={menuRef}
          >
            {normalizedOptions.map((option, index) => {
              const optionSelected = option.value === selectedValue;
              return (
                <div
                  key={option.value}
                  id={`${listboxId}-option-${index}`}
                  role="option"
                  className="rb-motion-feedback"
                  aria-selected={optionSelected}
                  data-active={index === activeIndex ? 'true' : undefined}
                  onMouseEnter={() => setActiveIndex(index)}
                  onClick={event => {
                    event.stopPropagation();
                    selectOption(index);
                  }}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: 'var(--rb-space-sm)',
                    padding: 'var(--rb-space-sm) var(--rb-space-md)',
                    borderRadius: 'var(--rb-radius-sm)',
                    cursor: 'pointer',
                    fontSize: 'var(--rb-text-sm)',
                    lineHeight: 'var(--rb-leading-sm)',
                    fontWeight: 500,
                    color: 'var(--rb-source-2c3a37)',
                    transition: 'background var(--rb-motion-control) var(--rb-motion-ease)',
                  }}
                >
                  {option.leading ? <Leading node={option.leading} /> : null}
                  <span style={{ flex: 1, minWidth: 0 }}>
                    {option.label}
                    {option.hint ? (
                      <span style={{ color: 'var(--rb-muted)' }}> {option.hint}</span>
                    ) : null}
                  </span>
                  {optionSelected ? (
                    <svg
                      width="15"
                      height="15"
                      viewBox="0 0 24 24"
                      fill="none"
                      aria-hidden="true"
                      style={{ color: 'var(--rb-teal)', flexShrink: 0 }}
                    >
                      <path
                        d="M5 12l4.5 4.5L19 7"
                        stroke="currentColor"
                        strokeWidth="2.2"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                      />
                    </svg>
                  ) : null}
                </div>
              );
            })}
          </div>
        </FloatingLayer>
      ) : null}
    </div>
  );
}

function FloatingLayer({ floating, children }: { floating: boolean; children: ReactNode }) {
  return floating && typeof document !== 'undefined'
    ? createPortal(children, document.body)
    : children;
}
