import { destinationKey, type ReaderDestination } from './companyBrainReaderState';

export const WIKI_TAB_LIMIT = 6;
export type WikiTab = {
  id: string;
  kind: 'page' | 'graph';
  destination: ReaderDestination;
  back: ReaderDestination[];
  forward: ReaderDestination[];
  scroll: number;
  positions: Record<string, number>;
};
export type WikiTabsState = { tabs: WikiTab[]; activeId: string; nextId: number };
export type WikiTabsAction =
  | { type: 'show' | 'sync-url'; destination: ReaderDestination; newTab?: boolean }
  | { type: 'activate' | 'close'; id: string }
  | { type: 'new-tab' | 'back' | 'forward' }
  | { type: 'scroll'; position: number }
  | { type: 'retarget'; from: ReaderDestination; to: ReaderDestination };
export function activeTab(state: WikiTabsState): WikiTab {
  return state.tabs.find(tab => tab.id === state.activeId) ?? state.tabs[0];
}
/** Graph view is the default tab; a fresh visit and closing the last tab both land there. */
export function initialWikiTabs(destination: ReaderDestination = { kind: 'graph' }): WikiTabsState {
  return {
    tabs: [
      {
        id: 'reader-0',
        kind: destination.kind === 'graph' ? 'graph' : 'page',
        destination,
        back: [],
        forward: [],
        scroll: 0,
        positions: {},
      },
    ],
    activeId: 'reader-0',
    nextId: 1,
  };
}
const equal = (left: ReaderDestination, right: ReaderDestination) =>
  destinationKey(left) === destinationKey(right);
function update(state: WikiTabsState, tab: WikiTab): WikiTabsState {
  return { ...state, tabs: state.tabs.map(item => (item.id === tab.id ? tab : item)) };
}
function navigate(
  state: WikiTabsState,
  tab: WikiTab,
  destination: ReaderDestination
): WikiTabsState {
  return update(state, {
    ...tab,
    destination,
    kind: destination.kind === 'graph' ? 'graph' : 'page',
    back: [...tab.back, tab.destination],
    forward: [],
    positions: { ...tab.positions, [destinationKey(tab.destination)]: tab.scroll },
    scroll: tab.positions[destinationKey(destination)] ?? 0,
  });
}
function swap(state: WikiTabsState, direction: 'back' | 'forward'): WikiTabsState {
  const tab = activeTab(state);
  const source = tab[direction];
  const destination = source.at(-1);
  if (!destination) return state;
  const other = direction === 'back' ? 'forward' : 'back';
  return update(state, {
    ...tab,
    destination,
    kind: destination.kind === 'graph' ? 'graph' : 'page',
    [direction]: source.slice(0, -1),
    [other]: [...tab[other], tab.destination],
    positions: { ...tab.positions, [destinationKey(tab.destination)]: tab.scroll },
    scroll: tab.positions[destinationKey(destination)] ?? 0,
  });
}
function add(state: WikiTabsState, destination: ReaderDestination): WikiTabsState {
  const tab: WikiTab = {
    id: `reader-${state.nextId}`,
    kind: destination.kind === 'graph' ? 'graph' : 'page',
    destination,
    back: [],
    forward: [],
    scroll: 0,
    positions: {},
  };
  // The graph tab is always first, as the reference inserts it; eviction never removes it.
  const tabs = tab.kind === 'graph' ? [tab, ...state.tabs] : [...state.tabs, tab];
  const evicted = tabs.findIndex(
    item => item.kind === 'page' && item.id !== state.activeId && item.id !== tab.id
  );
  if (tabs.length > WIKI_TAB_LIMIT && evicted >= 0) tabs.splice(evicted, 1);
  return { tabs, activeId: tab.id, nextId: state.nextId + 1 };
}
export function wikiTabsReducer(state: WikiTabsState, action: WikiTabsAction): WikiTabsState {
  const tab = activeTab(state);
  switch (action.type) {
    case 'show':
    case 'sync-url': {
      if (equal(tab.destination, action.destination)) return state;
      if (action.type === 'sync-url') {
        if (tab.back.at(-1) && equal(tab.back.at(-1)!, action.destination))
          return swap(state, 'back');
        if (tab.forward.at(-1) && equal(tab.forward.at(-1)!, action.destination))
          return swap(state, 'forward');
      }
      const holder = state.tabs.find(item => equal(item.destination, action.destination));
      if (holder) return { ...state, activeId: holder.id };
      // The graph lives only in the graph tab, and the graph tab holds only the graph.
      return action.newTab || tab.kind === 'graph' || action.destination.kind === 'graph'
        ? add(state, action.destination)
        : navigate(state, tab, action.destination);
    }
    case 'activate':
      return state.tabs.some(item => item.id === action.id)
        ? { ...state, activeId: action.id }
        : state;
    case 'close': {
      if (state.tabs.length === 1) return initialWikiTabs();
      const position = state.tabs.findIndex(item => item.id === action.id);
      if (position < 0) return state;
      const tabs = state.tabs.filter(item => item.id !== action.id);
      return {
        ...state,
        tabs,
        activeId: tab.id === action.id ? tabs[Math.max(0, position - 1)].id : state.activeId,
      };
    }
    case 'new-tab':
      return add(state, { kind: 'index' });
    case 'back':
      return swap(state, 'back');
    case 'forward':
      return swap(state, 'forward');
    case 'scroll':
      return update(state, { ...tab, scroll: Math.max(0, action.position) });
    case 'retarget': {
      const replace = (destination: ReaderDestination) =>
        equal(destination, action.from) ? action.to : destination;
      const tabs = state.tabs.map(item => ({
        ...item,
        destination: replace(item.destination),
        back: item.back.map(replace),
        forward: item.forward.map(replace),
      }));
      const keeper =
        tabs.find(item => item.id === state.activeId && equal(item.destination, action.to)) ??
        tabs.find(item => equal(item.destination, action.to));
      return {
        ...state,
        tabs: tabs.filter(item => item.id === keeper?.id || !equal(item.destination, action.to)),
      };
    }
  }
}
