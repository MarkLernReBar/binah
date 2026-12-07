// Ported from frontend/design-source/claude-export/Tabs.dc.html.
import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
} from 'react';

export type TabOption = string | { label: string; value: string; count?: number };

export type TabsProps = {
  options?: TabOption[];
  value?: string;
  onValueChange?: (value: string) => void;
};

function normalizeTab(option: TabOption) {
  return typeof option === 'string' ? { label: option, value: option } : option;
}

/** A tab's count as people read it: thousands separated ("9,561"). */
function formatCount(count: number): string {
  return count.toLocaleString('en-US');
}

const DEFAULT_OPTIONS: TabOption[] = ['Overview', 'Cadence', 'Activity'];

export function Tabs({
  options = DEFAULT_OPTIONS,
  value,
  onValueChange,
}: TabsProps) {
  const normalizedOptions = useMemo(() => options.map(normalizeTab), [options]);
  const [internalValue, setInternalValue] = useState(value ?? normalizedOptions[0]?.value ?? '');
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const tablistRef = useRef<HTMLDivElement | null>(null);
  const [indicator, setIndicator] = useState({ offset: 0, width: 0, visible: false });
  const controlled = value !== undefined && onValueChange != null;
  const currentValue = controlled ? value : internalValue;

  useEffect(() => {
    if (value !== undefined) setInternalValue(value);
  }, [value]);

  useLayoutEffect(() => {
    const tablist = tablistRef.current;
    const selectedIndex = normalizedOptions.findIndex(option => option.value === currentValue);
    const selected = tabRefs.current[selectedIndex];
    if (!tablist || !selected) return;
    const measure = () => {
      setIndicator({
        offset: selected.offsetLeft,
        width: selected.offsetWidth,
        visible: true,
      });
    };
    measure();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(tablist);
    // EVERY tab, not only the selected one: the underline's offset is the selected tab's
    // `offsetLeft`, which moves when a tab BEFORE it grows or shrinks. A count that
    // arrives after mount (an asynchronous queue total) widens an unselected tab without
    // resizing the tablist at desktop widths, so observing the selection alone would
    // leave the indicator under the wrong tab until the next tab switch.
    for (const index of normalizedOptions.keys()) {
      const node = tabRefs.current[index];
      if (node) observer?.observe(node);
    }
    document.fonts?.ready.then(measure).catch(() => undefined);
    return () => observer?.disconnect();
  }, [currentValue, normalizedOptions]);

  function selectTab(nextValue: string) {
    if (!controlled) setInternalValue(nextValue);
    onValueChange?.(nextValue);
  }

  function handleKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    let nextIndex: number | null = null;
    if (event.key === 'ArrowRight') nextIndex = (index + 1) % normalizedOptions.length;
    if (event.key === 'ArrowLeft') {
      nextIndex = (index - 1 + normalizedOptions.length) % normalizedOptions.length;
    }
    if (event.key === 'Home') nextIndex = 0;
    if (event.key === 'End') nextIndex = normalizedOptions.length - 1;
    if (nextIndex == null) return;
    event.preventDefault();
    const nextOption = normalizedOptions[nextIndex];
    if (!nextOption) return;
    selectTab(nextOption.value);
    tabRefs.current[nextIndex]?.focus();
  }

  return (
    <div
      role="tablist"
      ref={tablistRef}
      className="rb-tabs"
      style={{
        display: 'flex',
        gap: 'var(--rb-space-xl)',
        borderBottom: '1px solid var(--rb-source-eef1f0)',
      }}
    >
      <span
        aria-hidden="true"
        data-testid="tabs-selected-indicator"
        className="rb-tabs-indicator"
        style={
          {
            '--rb-tabs-indicator-x': `${indicator.offset}px`,
            '--rb-tabs-indicator-width': `${indicator.width}px`,
            opacity: indicator.visible ? 1 : 0,
          } as CSSProperties
        }
      />
      {normalizedOptions.map((option, index) => {
        const selected = option.value === currentValue;
        return (
          <button
            type="button"
            role="tab"
            key={option.value}
            ref={node => {
              tabRefs.current[index] = node;
            }}
            aria-label={
              option.count != null ? `${option.label} ${formatCount(option.count)}` : option.label
            }
            aria-selected={selected}
            tabIndex={selected ? 0 : -1}
            className="rb-tab rb-interactive-surface rb-focus-ring rb-touch-target rb-motion-feedback"
            onClick={() => selectTab(option.value)}
            onKeyDown={event => handleKeyDown(event, index)}
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 'var(--rb-space-sm)',
              padding: '0 var(--rb-space-3xs) var(--rb-space-md)',
              marginBottom: -1,
              border: 'none',
              borderBottom: '2px solid transparent',
              color: selected ? 'var(--rb-text)' : 'var(--rb-muted)',
              fontSize: 'var(--rb-text-base)',
              lineHeight: 'var(--rb-leading-base)',
              fontWeight: selected ? 700 : 500,
              cursor: 'pointer',
              transition: 'color var(--rb-motion-control) var(--rb-motion-ease)',
              whiteSpace: 'nowrap',
              background: 'transparent',
            }}
          >
            <span>{option.label}</span>
            {option.count != null ? (
              <span
                style={{
                  fontSize: 'var(--rb-text-2xs)',
                  lineHeight: 'var(--rb-leading-2xs)',
                  fontWeight: 700,
                  color: selected ? 'var(--rb-teal)' : 'var(--rb-muted)',
                  background: selected ? 'var(--rb-teal-soft)' : 'var(--rb-source-eef1f0)',
                  borderRadius: 'var(--rb-radius-pill)',
                  padding: 'var(--rb-space-3xs) var(--rb-space-sm)',
                  fontVariantNumeric: 'tabular-nums',
                }}
              >
                {formatCount(option.count)}
              </span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}
