import { describe, expect, it } from 'vitest';
import type { ReaderDestination } from './companyBrainReaderState';
import { activeTab, initialWikiTabs, WIKI_TAB_LIMIT, wikiTabsReducer } from './wikiTabs';
const page = (key: string): ReaderDestination => ({
  kind: 'page',
  pageKey: key,
  revision: null,
  focusClaim: null,
});
describe('Company Brain metadata tabs', () => {
  it('starts at Graph view', () =>
    expect(activeTab(initialWikiTabs())).toMatchObject({
      kind: 'graph',
      destination: { kind: 'graph' },
    }));
  it('follows real page destinations through back and forward beside the graph tab', () => {
    let state = initialWikiTabs();
    state = wikiTabsReducer(state, { type: 'show', destination: page('a') });
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'back' });
    expect(activeTab(state).destination).toEqual(page('a'));
    state = wikiTabsReducer(state, { type: 'forward' });
    expect(activeTab(state).destination).toEqual(page('b'));
    expect(state.tabs.map(tab => tab.destination)).toEqual([{ kind: 'graph' }, page('b')]);
  });
  it('FR17 reconciles browser POP without duplicating visits', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'sync-url', destination: page('a') });
    expect(activeTab(state).back).toHaveLength(0);
    expect(activeTab(state).forward).toEqual([page('b')]);
  });
  it('enforces six tabs, reuses pages and closes the active tab safely', () => {
    let state = initialWikiTabs();
    for (let i = 0; i < 8; i++)
      state = wikiTabsReducer(state, { type: 'show', destination: page(String(i)), newTab: true });
    expect(state.tabs).toHaveLength(WIKI_TAB_LIMIT);
    const id = state.activeId;
    state = wikiTabsReducer(state, { type: 'show', destination: page('7'), newTab: true });
    expect(state.activeId).toBe(id);
    state = wikiTabsReducer(state, { type: 'close', id });
    expect(state.tabs).toHaveLength(5);
    expect(state.tabs.some(tab => tab.id === state.activeId)).toBe(true);
  });
  it('FR02 retargets a legacy alias and deduplicates canonical tabs', () => {
    const alias = {
      ...page('legacy'),
      kind: 'page' as const,
      pageKey: 'legacy',
      revision: null,
      focusClaim: null,
      addressKind: 'wiki_subject' as const,
    };
    let state = initialWikiTabs(alias);
    state = wikiTabsReducer(state, { type: 'show', destination: page('a'), newTab: true });
    state = wikiTabsReducer(state, { type: 'retarget', from: alias, to: page('a') });
    expect(state.tabs).toHaveLength(1);
    expect(activeTab(state).destination).toEqual(page('a'));
  });
  it('FR16 distinguishes exact historical revisions of the same page', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, {
      type: 'show',
      destination: {
        kind: 'page',
        pageKey: 'a',
        revision: { kind: 'article', subject_key: 'a', revision_number: 1 },
        focusClaim: null,
      },
      newTab: true,
    });
    expect(state.tabs).toHaveLength(2);
  });
  it('restores metadata scroll position per exact destination on Back', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'scroll', position: 420 });
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'back' });
    expect(activeTab(state).scroll).toBe(420);
    expect(JSON.stringify(state)).not.toMatch(/scope_token|body_hash|markdown|cursor/);
  });
});

describe('Retained navigation safeguards', () => {
  it('reuses the tab that already holds the page instead of duplicating it', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b'), newTab: true });
    state = wikiTabsReducer(state, { type: 'show', destination: page('a'), newTab: true });
    expect(state.tabs.map(tab => tab.destination)).toEqual([page('a'), page('b')]);
    expect(activeTab(state).destination).toEqual(page('a'));
  });
  it('navigates inside the active page tab and records the page it left', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    expect(state.tabs).toHaveLength(1);
    expect(activeTab(state)).toMatchObject({
      destination: page('b'),
      back: [page('a')],
      forward: [],
    });
  });
  it('clears the forward stack when navigation branches', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'back' });
    expect(activeTab(state).forward).toEqual([page('b')]);
    state = wikiTabsReducer(state, { type: 'show', destination: page('c') });
    expect(activeTab(state)).toMatchObject({
      destination: page('c'),
      back: [page('a')],
      forward: [],
    });
  });
  it('is a no-op when the active tab already shows the page', () => {
    const state = initialWikiTabs(page('a'));
    expect(wikiTabsReducer(state, { type: 'show', destination: page('a') })).toBe(state);
  });
  it('opens in a new tab on request even from a page tab', () => {
    const state = wikiTabsReducer(initialWikiTabs(page('a')), {
      type: 'show',
      destination: page('b'),
      newTab: true,
    });
    expect(state.tabs.map(tab => tab.destination)).toEqual([page('a'), page('b')]);
    expect(activeTab(state).destination).toEqual(page('b'));
  });
  it('evicts the oldest inactive page tab when a seventh tab opens', () => {
    let state = initialWikiTabs(page('0'));
    for (let i = 1; i < 6; i++)
      state = wikiTabsReducer(state, { type: 'show', destination: page(String(i)), newTab: true });
    state = wikiTabsReducer(state, { type: 'activate', id: state.tabs[0].id });
    state = wikiTabsReducer(state, { type: 'show', destination: page('6'), newTab: true });
    expect(state.tabs.map(tab => tab.destination)).toEqual(
      ['0', '2', '3', '4', '5', '6'].map(page)
    );
    expect(state.tabs).toHaveLength(WIKI_TAB_LIMIT);
    expect(activeTab(state).destination).toEqual(page('6'));
  });
  it('swaps the page between the stacks', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'show', destination: page('c') });
    state = wikiTabsReducer(state, { type: 'back' });
    expect(activeTab(state)).toMatchObject({
      destination: page('b'),
      back: [page('a')],
      forward: [page('c')],
    });
    state = wikiTabsReducer(state, { type: 'forward' });
    expect(activeTab(state)).toMatchObject({
      destination: page('c'),
      back: [page('a'), page('b')],
      forward: [],
    });
  });
  it('does nothing on an empty stack', () => {
    const state = initialWikiTabs(page('a'));
    expect(wikiTabsReducer(state, { type: 'back' })).toBe(state);
    expect(wikiTabsReducer(state, { type: 'forward' })).toBe(state);
  });
  it('keeps each tab history to itself', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('x'), newTab: true });
    state = wikiTabsReducer(state, { type: 'show', destination: page('y') });
    expect(state.tabs.map(tab => tab.back)).toEqual([[], [page('x')]]);
  });
  it('closes a page tab and activates its left neighbour', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b'), newTab: true });
    state = wikiTabsReducer(state, { type: 'show', destination: page('c'), newTab: true });
    const closing = state.tabs[1].id;
    state = wikiTabsReducer(state, { type: 'activate', id: closing });
    state = wikiTabsReducer(state, { type: 'close', id: closing });
    expect(state.tabs.map(tab => tab.destination)).toEqual([page('a'), page('c')]);
    expect(activeTab(state).destination).toEqual(page('a'));
  });
  it('keeps the active tab when another tab closes', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b'), newTab: true });
    state = wikiTabsReducer(state, { type: 'close', id: state.tabs[0].id });
    expect(activeTab(state).destination).toEqual(page('b'));
  });
  it('falls back to Graph view when the last tab closes', () => {
    const state = initialWikiTabs(page('a'));
    const closed = wikiTabsReducer(state, { type: 'close', id: state.activeId });
    expect(closed).toEqual(initialWikiTabs());
    expect(activeTab(closed).destination).toEqual({ kind: 'graph' });
  });
  it('opens an index tab for a new page without changing the previous page', () => {
    const state = wikiTabsReducer(initialWikiTabs(page('a')), { type: 'new-tab' });
    expect(state.tabs.map(tab => tab.destination)).toEqual([page('a'), { kind: 'index' }]);
    expect(activeTab(state).destination).toEqual({ kind: 'index' });
  });
  it('navigates the active page tab for an external change and is idempotent', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'sync-url', destination: page('b') });
    expect(activeTab(state)).toMatchObject({ destination: page('b'), back: [page('a')] });
    expect(wikiTabsReducer(state, { type: 'sync-url', destination: page('b') })).toBe(state);
  });
  it('activates the tab that already holds the subject when a page tab is active', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b'), newTab: true });
    state = wikiTabsReducer(state, { type: 'sync-url', destination: page('a') });
    expect(state.tabs).toHaveLength(2);
    expect(activeTab(state).destination).toEqual(page('a'));
  });
  it('rewrites a page everywhere it appears, including history', () => {
    let state = initialWikiTabs(page('alias'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'show', destination: page('alias') });
    state = wikiTabsReducer(state, { type: 'back' });
    state = wikiTabsReducer(state, {
      type: 'retarget',
      from: page('alias'),
      to: page('canonical'),
    });
    expect(activeTab(state)).toMatchObject({
      destination: page('b'),
      back: [page('canonical')],
      forward: [page('canonical')],
    });
  });
  it('shows the index when the address loses its page and restores the page on browser Forward', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'sync-url', destination: { kind: 'index' } });
    expect(activeTab(state)).toMatchObject({ destination: { kind: 'index' }, back: [page('a')] });
    state = wikiTabsReducer(state, { type: 'sync-url', destination: page('a') });
    expect(activeTab(state)).toMatchObject({
      destination: page('a'),
      forward: [{ kind: 'index' }],
    });
  });
  it('keeps the active tab when two tabs hold the same page', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    const original = state.activeId;
    state = wikiTabsReducer(state, { type: 'show', destination: page('a'), newTab: true });
    state = wikiTabsReducer(state, { type: 'activate', id: original });
    state = wikiTabsReducer(state, { type: 'back' });
    expect(state.tabs.map(tab => tab.destination)).toEqual([page('a'), page('a')]);
    expect(wikiTabsReducer(state, { type: 'show', destination: page('a') })).toBe(state);
    expect(wikiTabsReducer(state, { type: 'sync-url', destination: page('a') })).toBe(state);
  });
});

describe('The graph tab', () => {
  const graph: ReaderDestination = { kind: 'graph' };
  it('keeps the graph in place and opens anything else beside it', () => {
    let state = initialWikiTabs();
    state = wikiTabsReducer(state, { type: 'show', destination: page('a') });
    state = wikiTabsReducer(state, { type: 'activate', id: state.tabs[0].id });
    state = wikiTabsReducer(state, { type: 'show', destination: { kind: 'index' } });
    expect(state.tabs.map(tab => tab.destination)).toEqual([graph, page('a'), { kind: 'index' }]);
    expect(state.tabs[0]).toMatchObject({ kind: 'graph', back: [], forward: [] });
  });
  it('activates the existing graph tab, or inserts one first, and never navigates a page tab to it', () => {
    let state = initialWikiTabs(page('a'));
    state = wikiTabsReducer(state, { type: 'show', destination: page('b') });
    state = wikiTabsReducer(state, { type: 'show', destination: graph });
    expect(state.tabs.map(tab => tab.destination)).toEqual([graph, page('b')]);
    expect(activeTab(state).kind).toBe('graph');
    expect(state.tabs[1].back).toEqual([page('a')]);
    const graphId = state.activeId;
    state = wikiTabsReducer(state, { type: 'activate', id: state.tabs[1].id });
    state = wikiTabsReducer(state, { type: 'sync-url', destination: graph });
    expect(state.activeId).toBe(graphId);
    expect(state.tabs).toHaveLength(2);
  });
  it('opens New tab as the Brain index', () => {
    const state = wikiTabsReducer(initialWikiTabs(), { type: 'new-tab' });
    expect(state.tabs.map(tab => tab.destination)).toEqual([graph, { kind: 'index' }]);
  });
  it('never evicts the graph tab at the tab limit', () => {
    let state = initialWikiTabs();
    for (let i = 0; i < WIKI_TAB_LIMIT + 2; i++)
      state = wikiTabsReducer(state, { type: 'show', destination: page(String(i)), newTab: true });
    expect(state.tabs).toHaveLength(WIKI_TAB_LIMIT);
    expect(state.tabs[0].destination).toEqual(graph);
    expect(state.tabs.slice(1).map(tab => tab.destination)).toEqual(
      ['3', '4', '5', '6', '7'].map(page)
    );
  });
  it('browser Back from a page opened from the graph reactivates the graph and Forward the page', () => {
    let state = initialWikiTabs();
    const graphId = state.activeId;
    state = wikiTabsReducer(state, { type: 'show', destination: page('a'), newTab: true });
    const pageId = state.activeId;
    state = wikiTabsReducer(state, { type: 'sync-url', destination: graph });
    expect(state.activeId).toBe(graphId);
    state = wikiTabsReducer(state, { type: 'sync-url', destination: page('a') });
    expect(state.activeId).toBe(pageId);
    expect(state.tabs.map(tab => [tab.back, tab.forward])).toEqual([
      [[], []],
      [[], []],
    ]);
  });
});
