/**
 * Wiki canvas chrome: the tab strip (demo:946-959) and the page toolbar with
 * back/forward and the breadcrumb (demo:973-980). Presentational only; the tab
 * model lives in `wikiTabs.ts` and the URL stays the panel's concern.
 */
import { useEffect, useRef, type KeyboardEvent } from 'react';
import { Button, DcIcon } from '@/design-system';
import type { WikiTab } from './wikiTabs';

export const WIKI_TABPANEL_ID = 'wiki-tabpanel';
export const wikiTabDomId = (id: string) => `wiki-tab-${id}`;

export function WikiTabStrip({
  tabs,
  activeId,
  labelFor,
  onActivate,
  onClose,
  onNew,
}: {
  tabs: WikiTab[];
  activeId: string;
  labelFor: (tab: WikiTab) => string;
  onActivate: (id: string) => void;
  onClose: (id: string) => void;
  onNew: () => void;
}) {
  /**
   * Delete unmounts the focused tab, which would drop focus to the document body.
   * The strip asks for focus on the tab that becomes active once the close lands.
   */
  const focusAfterClose = useRef(false);
  useEffect(() => {
    if (!focusAfterClose.current) return;
    focusAfterClose.current = false;
    document.getElementById(wikiTabDomId(activeId))?.focus();
  }, [tabs, activeId]);

  /** Manual activation: arrows move focus, Enter or Space opens, Delete closes. */
  function onKeyDown(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const tab = tabs[index];
    if ((event.key === 'Delete' || event.key === 'Backspace') && tab.kind === 'page') {
      event.preventDefault();
      focusAfterClose.current = true;
      onClose(tab.id);
      return;
    }
    const step = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0;
    const home = event.key === 'Home';
    const end = event.key === 'End';
    if (!step && !home && !end) return;
    event.preventDefault();
    const next = home
      ? tabs[0]
      : end
        ? tabs[tabs.length - 1]
        : tabs[(index + step + tabs.length) % tabs.length];
    document.getElementById(wikiTabDomId(next.id))?.focus();
  }

  return (
    <div className="wiki-tabs">
      <div className="wiki-tablist" role="tablist" aria-label="Knowledge canvas">
        {tabs.map((tab, index) => {
          const active = tab.id === activeId;
          const label = labelFor(tab);
          return (
            <div
              key={tab.id}
              role="presentation"
              className={'wiki-tab' + (active ? ' is-active' : '')}
            >
              <Button
                layout="unstyled"
                role="tab"
                id={wikiTabDomId(tab.id)}
                aria-selected={active}
                aria-controls={WIKI_TABPANEL_ID}
                aria-keyshortcuts={tab.kind === 'page' ? 'Delete' : undefined}
                tabIndex={active ? 0 : -1}
                className="wiki-tab-label rb-type-reader-tab rb-focus-ring"
                onClick={() => onActivate(tab.id)}
                onKeyDown={event => onKeyDown(event, index)}
              >
                <DcIcon name={tab.kind === 'graph' ? 'layers' : 'file'} size={13} />
                <span>{label}</span>
              </Button>
              {tab.kind === 'page' ? (
                // Pointer shortcut only: the keyboard path is Delete on the focused tab.
                <Button
                  layout="unstyled"
                  className="wiki-tab-close"
                  aria-hidden="true"
                  tabIndex={-1}
                  aria-label={`Close ${label}`}
                  onClick={() => onClose(tab.id)}
                >
                  <DcIcon name="x" size={12} />
                </Button>
              ) : null}
            </div>
          );
        })}
      </div>
      <Button
        layout="unstyled"
        className="wiki-tab-new rb-focus-ring"
        aria-label="New tab"
        title="New tab"
        onClick={onNew}
      >
        <DcIcon name="plus" size={14} />
      </Button>
    </div>
  );
}

/**
 * Back and Forward through the canvas's own history. Each arrow renders only when it has a place to
 * go, and the bar renders only when one does: a disabled arrow with nowhere to go was a dead control
 * (sweep P1-9). It has no breadcrumb, because the active tab already names what the canvas shows.
 */
export function WikiToolbar({
  canBack,
  canForward,
  onBack,
  onForward,
}: {
  canBack: boolean;
  canForward: boolean;
  onBack: () => void;
  onForward: () => void;
}) {
  if (!canBack && !canForward) return null;
  return (
    <div className="wiki-toolbar" role="toolbar" aria-label="Page navigation">
      {canBack ? (
        <Button
          layout="unstyled"
          className="wiki-toolbar-button rb-focus-ring"
          aria-label="Back"
          onClick={onBack}
        >
          <DcIcon name="arrow-right" size={15} style={{ transform: 'scaleX(-1)' }} />
        </Button>
      ) : null}
      {canForward ? (
        <Button
          layout="unstyled"
          className="wiki-toolbar-button rb-focus-ring"
          aria-label="Forward"
          onClick={onForward}
        >
          <DcIcon name="arrow-right" size={15} />
        </Button>
      ) : null}
    </div>
  );
}
