import { ApiClientError } from '@/data/apiClient';
import { useEntitlements } from '@/data/useEntitlements';
import { useSessionIdentity } from '@/data/useSessionIdentity';
import { Banner, Button, EmptyState } from '@/design-system';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useSearchParams } from 'react-router-dom';
import { BrainPageHistory } from '../brain/BrainPageHistory';
import { isAdminRole, useWaitingBrainPages } from '../brain/useWaitingBrainPages';
import { CompanyBrainContextRail } from './CompanyBrainContextRail';
import { ConnectedPages } from './ConnectedPages';
import { CompanyBrainDocument } from './CompanyBrainDocument';
import { CompanyBrainPageActions } from './CompanyBrainPageActions';
import { CompanyBrainTree, formatAuthorityLabel, isWindowedRead } from './CompanyBrainTree';
import './Wiki.css';
import { browseFilterFor, INITIAL_GRAPH_VIEW, LibraryGraphWorkspace } from './WikiGraph';
import { resetWikiGraphCaches } from './WikiGraphCanvas';
import { WIKI_TABPANEL_ID, wikiTabDomId, WikiTabStrip, WikiToolbar } from './WikiTabStrip';
import { LoadingElapsed, useElapsedSeconds } from './wikiLoadingProgress';
import {
  destinationFromParams,
  destinationKey,
  destinationParams,
  useRegisterKnowledgeDocument,
  type ReaderDestination,
} from './companyBrainReaderState';
import { useCompanyBrainLibraryGraph } from './useCompanyBrainLibraryGraph';
import { useCompanyBrainReader } from './useCompanyBrainReader';
import { useLibrarySearch } from './useLibrarySearch';
import {
  CatalogProtocolError,
  fetchWikiCatalog,
  fetchWikiCatalogChanges,
} from './wikiCatalogAdapter';
import {
  changesCanContinue,
  type CatalogPage,
  type CatalogQuery,
  type RecentChangePage,
} from './wikiCatalogContracts';
import {
  activeTab,
  initialWikiTabs,
  wikiTabsReducer,
  type WikiTab,
  type WikiTabsAction,
} from './wikiTabs';

/**
 * Deadline for the whole-library collection reads (catalog, changes).
 *
 * The reader's page read is bounded (useCompanyBrainReader's FIRST_READ_MS);
 * these two were not, so a transport that accepted the socket and then stalled
 * (a drained ECS task, a hung tenant-resolution query) left catalogBusy and
 * changesBusy pinned true forever -- the rail read "Loading library" and
 * "Load recent changes" never became usable, with no error and no retry. The
 * deadline turns that non-answer into the same honest, reloadable failure a
 * 5xx already produces.
 *
 * TEMPORARY accommodation. The catalog's answer carries `answer_bound`, and on staging
 * (2026-10-20) it reported bound_seconds 13, elapsed_seconds 16.2-16.6 and overhead_seconds
 * 2.5-3.2: the answer arrived after its own bound. The 15 s deadline aborted those reads
 * while the server was still completing them, so this deadline sits above the measured
 * elapsed time with headroom. Lower it once the backend's elapsed_seconds stays at or under
 * bound_seconds. The abort still ends a transport that never answers.
 */
/** `answer_bound.bound_seconds`: the server's answer bound for a collection read. */
const SERVER_ANSWER_BOUND_MS = 13_000;
/**
 * Excess past the bound, measured on staging: elapsed 16.2-16.6 s less the 13 s bound is
 * 3.2-3.6 s (`overhead_seconds` itself reports 2.5-3.2 s). The high end is used.
 */
const SERVER_OVERHEAD_MS = 3_600;
const COLLECTION_READ_MS = SERVER_ANSWER_BOUND_MS + SERVER_OVERHEAD_MS + 8_400;
/**
 * Restarts allowed for one collection read that lost its race with a writer.
 *
 * A catalog or recent-changes read answers HTTP 409 when a guarded library table
 * changed while it was open (research publication, enrollment, integration
 * admission). The server is saying the library moved — not that access did — so
 * the read is simply taken again from its first page. Bounded per user action: at
 * most two restarts, then the rail states the cause and offers a control. Nothing
 * retries on a timer, so a busy tenant cannot produce a retry storm.
 */
const COLLECTION_RESTART_LIMIT = 2;
/** The catalog's honest stop once its restarts are spent: the cause, then a control. */
const CATALOG_CHANGED_ERROR =
  'The library changed while it was loading. Reload library to read it again.';
/** The same stop for recent changes, whose control is Try again. */
const CHANGES_CHANGED_ERROR =
  'The library changed while it was loading. Try again to read recent changes.';

/** A read the library moved under: HTTP 409 CatalogChanged, never an access answer. */
function libraryChanged(error: unknown) {
  return error instanceof ApiClientError && error.status === 409;
}
/**
 * The library's page count, measured from the pages the panel is already holding.
 *
 * The catalog answers in two independent sweeps: the entries window and the facet
 * counts. A complete entries window is the whole filtered library, so its length is
 * the exact authorized page count -- but the facet sweep is a second pass over the
 * same population and on a large library it does not finish inside one read. Waiting
 * for it left the footer on "Library count not yet measured" forever while the list
 * beside it held pages. The server's own count stays the authority whenever it did
 * measure it, and an incomplete window still measures nothing.
 */
export function measuredCounts(page: CatalogPage): CatalogPage['counts'] {
  // A windowed scan completes over the most recent revisions only; measuring it would state a
  // false library total, so it keeps the server's uncounted state.
  if (page.counts.counts_complete || !page.pagination.complete || isWindowedRead(page))
    return page.counts;
  const measured = new Map<string, number>();
  for (const entry of page.entries)
    measured.set(entry.authority_kind, (measured.get(entry.authority_kind) ?? 0) + 1);
  const byAuthority: CatalogPage['counts']['by_authority'] = [...measured.entries()]
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([key, count]) => ({
      key,
      label: formatAuthorityLabel(key),
      count,
      count_basis: 'exact' as const,
    }));
  return {
    ...page.counts,
    library_pages: page.entries.length,
    counts_complete: true,
    by_authority: byAuthority,
  };
}

/**
 * Move focus to the reader's document title.
 *
 * Selected by its type role, never by outline level: the title is the article's
 * own heading and its level is a presentation choice. Selecting `h1` meant that
 * choice silently decided whether focus moved, so correcting the outline moved
 * focus to `<body>`. The status placeholder is deliberately not matched — it is
 * a role-less `rb-type-page` heading and is never a landing place.
 */
function focusDocumentTitle(container: HTMLElement | null) {
  container?.querySelector<HTMLElement>('.company-brain-document > .rb-type-reader-title')?.focus();
}

export function WikiPanel({ active = true }: { active?: boolean }) {
  const location = useLocation();
  const queryClient = useQueryClient();
  const [params, setParams] = useSearchParams();
  let destination: ReaderDestination = { kind: 'index' };
  let navigationError = '';
  try {
    destination = destinationFromParams(params);
  } catch {
    navigationError = 'This revision address is invalid. Open the library to continue.';
  }
  const identity = useSessionIdentity();
  const entitlements = useEntitlements();
  // The reader's authorization is the entitlements payload. Session identity
  // only contributes the per-user scope segment, and `fetchSessionIdentity`
  // deliberately degrades to `userId: null` (a missing name/profile is cosmetic
  // and must not interrupt the session). So a settled session with no usable
  // user id still opens the library; requiring the id here issued no read at
  // all and pinned the rail on the access state. Identity is still awaited to
  // settle before the scope arms, so its own first success never reads as an
  // access change in the authority subscription below.
  const scope =
    identity.isSuccess &&
    entitlements.isSuccess &&
    entitlements.data.organization.id &&
    entitlements.data.role
      ? JSON.stringify([
          identity.data.userId ?? null,
          entitlements.data.organization.id,
          entitlements.data.role,
          entitlements.data.features,
          entitlements.data.modules,
        ])
      : null;
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const canManage = entitlements.isSuccess && isAdminRole(entitlements.data.role);
  const waitingBrainPages = useWaitingBrainPages({ canManage });
  const reader = useCompanyBrainReader(active ? scope : null);
  const historyChoices = useRef<HTMLFieldSetElement>(null);
  useEffect(() => {
    if (reader.historyChoicesOpen) historyChoices.current?.querySelector('button')?.focus();
  }, [reader.historyChoicesOpen]);
  const libraryGraph = useCompanyBrainLibraryGraph(active ? scope : null, {
    onAuthorityLoss: () => accessChanged.current(),
  });
  const [tabs, setTabs] = useState(() => initialWikiTabs(destination));
  const tabsRef = useRef(tabs);
  tabsRef.current = tabs;
  const [catalog, setCatalog] = useState<CatalogPage | null>(null);
  const [query, setQuery] = useState<CatalogQuery>({});
  const [search, setSearch] = useState('');
  const [collapsed, setCollapsed] = useState<string[]>([]);
  const [catalogBusy, setCatalogBusy] = useState(false);
  const [catalogError, setCatalogError] = useState('');
  const [changes, setChanges] = useState<RecentChangePage | null>(null);
  const [changesBusy, setChangesBusy] = useState(false);
  const [changesError, setChangesError] = useState('');
  const [graphView, setGraphView] = useState(INITIAL_GRAPH_VIEW);
  const [panel, setPanel] = useState<'pages' | 'links' | null>(null);
  const [create, setCreate] = useState(false);
  const [authorizationLost, setAuthorizationLost] = useState(false);
  const initialized = useRef(false);
  const priorActive = useRef(active);
  const catalogCursors = useRef(new Set<string>());
  const changesCursors = useRef(new Set<string>());
  const pageTitlesRef = useRef(new Map<string, string>());
  const priorScope = useRef(scope);
  const collectionGeneration = useRef(0);
  const catalogAbort = useRef<AbortController | null>(null);
  const changesAbort = useRef<AbortController | null>(null);
  // A Recent changes read the reader started from its own control: focus moves once it finishes,
  // only if focus fell to <body>, to the alert if it failed or else the section heading.
  const changesFocus = useRef(false);
  const changesSeconds = useElapsedSeconds(changesBusy);
  const changesAlert = useRef<HTMLDivElement>(null);
  const skipRoute = useRef<string | null>(null);
  const lastLocation = useRef('');
  const scroll = useRef<HTMLDivElement>(null);
  const restoreScroll = useRef(0);
  const focusAfterRead = useRef(false);
  const pagesButton = useRef<HTMLButtonElement>(null);
  const linksButton = useRef<HTMLButtonElement>(null);
  const createButton = useRef<HTMLButtonElement>(null);
  // Header Create moves focus into the editor title; Cancel returns it to the opener.
  const createFocus = useRef<'title' | 'return' | null>(null);
  const createReturn = useRef<HTMLButtonElement | null>(null);
  const createTitle = useRef<HTMLInputElement | null>(null);
  const [needsScrollContent, setNeedsScrollContent] = useState(false);
  const currentTab = activeTab(tabs);
  const selected = currentTab.destination;
  const scopeChanged = initialized.current && priorScope.current !== scope;
  const document = scopeChanged ? null : reader.state.document;
  const pageDocument = selected.kind === 'page' ? document : null;
  useRegisterKnowledgeDocument(
    destination,
    reader.state,
    active && Boolean(scope) && !scopeChanged
  );
  // The search box owns the whole-library read. It stops for the same reasons the rail
  // stops: no active panel, no settled authority, or an authority change being resolved.
  const [librarySearch, submitSearch] = useLibrarySearch({
    scope: active && !authorizationLost && !scopeChanged ? scope : null,
    query: search,
    onAuthorityLoss: () => accessChanged.current(),
  });

  function disposeCollections() {
    collectionGeneration.current += 1;
    changesFocus.current = false;
    catalogAbort.current?.abort();
    changesAbort.current?.abort();
    catalogAbort.current = null;
    changesAbort.current = null;
    setCatalog(null);
    setChanges(null);
    libraryGraph.clear();
    setGraphView(INITIAL_GRAPH_VIEW);
    catalogCursors.current.clear();
    changesCursors.current.clear();
    pageTitlesRef.current.clear();
    setCatalogBusy(false);
    setChangesBusy(false);
    resetWikiGraphCaches();
    queryClient.removeQueries({ queryKey: ['knowledge-wiki-revisions'] });
  }
  function denyCollections(error: unknown) {
    // 409 is deliberately absent: the library moving under a read is not an access
    // change, so it restarts the read instead of clearing the reader (see
    // COLLECTION_RESTART_LIMIT). Only an answer about authority ends the surface.
    if (error instanceof ApiClientError && [401, 403, 404].includes(error.status)) {
      reader.clear();
      disposeCollections();
      setAuthorizationLost(true);
    }
  }
  async function loadCatalog(
    nextQuery: CatalogQuery = query,
    more: false | 'pages' | 'facets' = false
  ) {
    if (!scope || !active || (more && catalogAbort.current)) return;
    const cursor =
      more === 'facets'
        ? catalog?.facets.next_cursor
        : more
          ? catalog?.pagination.next_cursor
          : null;
    if (more && !cursor) return;
    if (!more) catalogCursors.current.clear();
    catalogAbort.current?.abort();
    const epoch = collectionGeneration.current;
    const previous = more ? catalog : null;
    setQuery(nextQuery);
    setCatalogBusy(true);
    setCatalogError('');
    if (!more) setCatalog(null);
    for (let restarts = 0; ; ) {
      // A restart is the same request read fresh: no cursor and no expected state,
      // because the state the reader held is exactly what the server refused.
      const fresh = restarts > 0;
      const controller = new AbortController();
      catalogAbort.current = controller;
      let timedOut = false;
      const timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, COLLECTION_READ_MS);
      let again = false;
      try {
        const result = await fetchWikiCatalog(nextQuery, {
          signal: controller.signal,
          cursor: fresh ? undefined : (cursor ?? undefined),
          expectedState: fresh ? undefined : previous?.read_state,
        });
        if (
          controller.signal.aborted ||
          epoch !== collectionGeneration.current ||
          scopeRef.current !== scope
        )
          return;
        if (fresh) catalogCursors.current.clear();
        else if (cursor) catalogCursors.current.add(cursor);
        if (
          result.read_state.purpose !== 'catalog' ||
          (!fresh && previous && previous.read_state.query_hash !== result.read_state.query_hash) ||
          [result.pagination.next_cursor, result.facets.next_cursor].some(
            next => next && catalogCursors.current.has(next)
          )
        )
          throw new CatalogProtocolError('catalog.continuation');
        const entries = [...(fresh ? [] : (previous?.entries ?? [])), ...result.entries].filter(
          (row, i, rows) => rows.findIndex(item => item.page_key === row.page_key) === i
        );
        setCatalog({ ...result, entries, counts: measuredCounts({ ...result, entries }) });
        // Both collections scan the library; finish its catalog before starting the graph.
        if (navigation.current.destination.kind === 'graph') libraryGraph.ensure();
        return;
      } catch (error) {
        if (epoch !== collectionGeneration.current || (!timedOut && controller.signal.aborted))
          return;
        if (!timedOut && libraryChanged(error) && restarts < COLLECTION_RESTART_LIMIT) {
          restarts += 1;
          again = true;
        } else {
          if (!timedOut) denyCollections(error);
          setCatalogError(
            timedOut
              ? 'The library did not answer in time. Nothing changed. Use Reload library to try again.'
              : libraryChanged(error)
                ? CATALOG_CHANGED_ERROR
                : 'The library could not be read. Reload to start a fresh search.'
          );
        }
      } finally {
        clearTimeout(timer);
        // Only the read that still owns the slot may retire it: a superseded read must
        // not clear the busy state its replacement is still holding.
        if (catalogAbort.current === controller) {
          catalogAbort.current = null;
          if (!again) setCatalogBusy(false);
        }
      }
      if (!again) return;
    }
  }
  /**
   * The library list for `next`. The free text in the search box never reaches this read:
   * the whole-library search answers the words, and filters only ever narrow the list.
   */
  function loadLibrary(next: CatalogQuery = query) {
    return loadCatalog({ ...next, q: '' });
  }
  /** The search box belongs to the whole-library read; this handler only holds its text. */
  function typeSearch(value: string) {
    setSearch(value);
  }
  async function loadChanges() {
    // `changesCanContinue` refuses a continuation the server did not advance, so a
    // repeat call cannot re-request the same window.
    if (!scope || !active || changesAbort.current || (changes && !changesCanContinue(changes)))
      return;
    const epoch = collectionGeneration.current;
    changesFocus.current = true;
    setChangesBusy(true);
    setChangesError('');
    for (let restarts = 0; ; ) {
      // The first page again, with no cursor and no expected state: a 409 refuses the
      // state the reader held, so the replacement read must not present it.
      const fresh = restarts > 0;
      const controller = new AbortController();
      changesAbort.current = controller;
      let timedOut = false;
      const timer = setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, COLLECTION_READ_MS);
      let again = false;
      try {
        const result = await fetchWikiCatalogChanges({
          signal: controller.signal,
          cursor: fresh ? undefined : (changes?.pagination.next_cursor ?? undefined),
          expectedState: fresh ? undefined : changes?.read_state,
        });
        if (
          controller.signal.aborted ||
          epoch !== collectionGeneration.current ||
          scopeRef.current !== scope
        )
          return;
        if (fresh) changesCursors.current.clear();
        else if (changes?.pagination.next_cursor)
          changesCursors.current.add(changes.pagination.next_cursor);
        if (
          result.read_state.purpose !== 'changes' ||
          (!fresh && changes && changes.read_state.query_hash !== result.read_state.query_hash) ||
          (result.pagination.next_cursor &&
            changesCursors.current.has(result.pagination.next_cursor))
        )
          throw new CatalogProtocolError('changes.continuation');
        setChanges({
          ...result,
          entries: [...(fresh ? [] : (changes?.entries ?? [])), ...result.entries],
        });
        return;
      } catch (error) {
        if (epoch !== collectionGeneration.current || (!timedOut && controller.signal.aborted))
          return;
        if (!timedOut && libraryChanged(error) && restarts < COLLECTION_RESTART_LIMIT) {
          restarts += 1;
          again = true;
        } else {
          if (!timedOut) denyCollections(error);
          setChangesError(
            timedOut
              ? 'Recent changes did not answer in time. Nothing changed. Try again.'
              : libraryChanged(error)
                ? CHANGES_CHANGED_ERROR
                : 'Recent changes could not be read. Try again.'
          );
        }
      } finally {
        clearTimeout(timer);
        // As in loadCatalog: a superseded changes read must not end the replacement's
        // busy state.
        if (changesAbort.current === controller) {
          changesAbort.current = null;
          if (!again) setChangesBusy(false);
        }
      }
      if (!again) return;
    }
  }
  function dispatch(action: WikiTabsAction) {
    const next = wikiTabsReducer(tabsRef.current, action);
    tabsRef.current = next;
    setTabs(next);
    return next;
  }
  function begin(next: ReaderDestination) {
    createFocus.current = null;
    setCreate(false);
    setPanel(null);
    if (next.kind === 'page') void reader.open(next);
    else {
      // A settled page stays the graph's anchor; in-flight page work is abandoned.
      if (next.kind !== 'graph' || (selected.kind !== 'graph' && reader.state.busy)) reader.clear();
      if (next.kind === 'graph' && catalog && !catalogAbort.current) libraryGraph.ensure();
    }
    if (scroll.current) scroll.current.scrollTop = 0;
  }
  function follow(next: ReaderDestination) {
    skipRoute.current = destinationKey(next);
    begin(next);
    setParams(destinationParams(next));
  }
  function open(next: ReaderDestination, newTab = false) {
    restoreScroll.current = 0;
    focusAfterRead.current = next.kind === 'page';
    const updated = dispatch({ type: 'show', destination: next, newTab });
    follow(activeTab(updated).destination);
  }
  function tabAction(action: WikiTabsAction) {
    focusAfterRead.current = false;
    const updated = dispatch(action);
    const tab = activeTab(updated);
    restoreScroll.current = tab.scroll;
    follow(tab.destination);
  }
  const authoritySnapshot = useRef({
    entitlements: entitlements.data,
    'session-identity': identity.data,
  });
  authoritySnapshot.current = {
    entitlements: entitlements.data,
    'session-identity': identity.data,
  };
  const accessChanged = useRef(() => undefined as void);
  accessChanged.current = () => {
    reader.clear();
    disposeCollections();
    setCreate(false);
    setAuthorizationLost(true);
  };
  useEffect(
    () =>
      queryClient.getQueryCache().subscribe(event => {
        const key: unknown = event.query.queryKey[0];
        if (!initialized.current || (key !== 'entitlements' && key !== 'session-identity')) return;
        if (
          event.type !== 'removed' &&
          (event.type !== 'updated' ||
            !['invalidate', 'error', 'success'].includes(event.action.type))
        )
          return;
        const changed =
          JSON.stringify(event.query.state.data) !== JSON.stringify(authoritySnapshot.current[key]);
        if (
          event.type === 'removed' ||
          event.query.state.isInvalidated ||
          event.query.state.status === 'error' ||
          changed
        )
          accessChanged.current();
      }),
    [queryClient]
  );
  const routeKey = destinationKey(destination);
  // Only a navigation intent starts reads; fresh render callbacks cannot create intent.
  const navigation = useRef({
    disposeCollections,
    authorizationLost,
    destination,
    navigationError,
    begin,
    loadCatalog,
    loadLibrary,
    query,
  });
  navigation.current = {
    disposeCollections,
    authorizationLost,
    destination,
    navigationError,
    begin,
    loadCatalog,
    loadLibrary,
    query,
  };
  const navigationLifecycle = useMemo(
    () => ({ scope, locationKey: location.key, routeKey, active }),
    [scope, location.key, routeKey, active]
  );
  const currentNavigationLifecycle = useRef(navigationLifecycle);
  currentNavigationLifecycle.current = navigationLifecycle;
  useEffect(() => {
    const cleanup = () => {
      if (currentNavigationLifecycle.current !== navigationLifecycle) return;
      initialized.current = false;
      priorActive.current = false;
      lastLocation.current = '';
    };
    if (priorScope.current !== scope && initialized.current) {
      priorScope.current = scope;
      navigation.current.disposeCollections();
      setCreate(false);
      setAuthorizationLost(true);
      return cleanup;
    }
    priorScope.current = scope;
    const { authorizationLost, destination, navigationError, begin, loadLibrary } =
      navigation.current;
    if (!active) {
      priorActive.current = false;
      navigation.current.disposeCollections();
      setCreate(false);
      return cleanup;
    }
    const returning = !priorActive.current;
    priorActive.current = true;
    if (!scope || authorizationLost) return cleanup;
    if (!initialized.current || returning) {
      initialized.current = true;
      void loadLibrary();
    }
    if (lastLocation.current === location.key) return cleanup;
    lastLocation.current = location.key;
    if (skipRoute.current === routeKey) {
      skipRoute.current = null;
      return cleanup;
    }
    const updated = dispatch({ type: 'sync-url', destination });
    restoreScroll.current = activeTab(updated).scroll;
    focusAfterRead.current = false;
    if (!navigationError) begin(destination);
    return cleanup;
  }, [scope, location.key, routeKey, active, navigationLifecycle]);
  useEffect(
    () => () => {
      collectionGeneration.current += 1;
      catalogAbort.current?.abort();
      changesAbort.current?.abort();
      resetWikiGraphCaches();
    },
    []
  );
  useEffect(() => {
    if (!pageDocument) return;
    if (!scopeChanged && !authorizationLost && pageDocument.page.entry.title) {
      pageTitlesRef.current.set(pageDocument.page.entry.page_key, pageDocument.page.entry.title);
    }
    if (focusAfterRead.current) {
      focusDocumentTitle(scroll.current);
      focusAfterRead.current = false;
    }
    const canonical = reader.selector;
    if (
      canonical &&
      selected.kind === 'page' &&
      destinationKey(canonical) !== destinationKey(selected)
    ) {
      dispatch({ type: 'retarget', from: selected, to: canonical });
      skipRoute.current = destinationKey(canonical);
      setParams(destinationParams(canonical), { replace: true });
    }
    if (restoreScroll.current && scroll.current) {
      const maximum = scroll.current.scrollHeight - scroll.current.clientHeight;
      if (maximum >= restoreScroll.current) {
        scroll.current.scrollTop = restoreScroll.current;
        restoreScroll.current = 0;
        setNeedsScrollContent(false);
      } else setNeedsScrollContent(true);
    }
  }, [pageDocument, reader.selector, selected, setParams, scopeChanged, authorizationLost]);
  useEffect(() => {
    if (create && createFocus.current === 'title') {
      // The editor renders below the index; focusing scrolls the reader to it. Opening from a
      // page remounts the editor once the index route settles, so a new field is focused again.
      const title = scroll.current?.querySelector<HTMLInputElement>('#wiki-editor-title');
      if (title && title !== createTitle.current) {
        title.focus();
        createTitle.current = title;
      }
    } else if (!create) {
      createTitle.current = null;
      if (createFocus.current === 'return') (createReturn.current ?? createButton.current)?.focus();
      createFocus.current = null;
    }
  });
  useEffect(() => {
    if (changesBusy || !changesFocus.current) return;
    changesFocus.current = false;
    // Focus moves only where a removed control's focus falls; if the reader has moved on, leave it.
    const active = window.document.activeElement;
    if (active && active !== window.document.body) return;
    if (changesError) changesAlert.current?.focus();
    else focusDocumentTitle(scroll.current);
  }, [changesBusy, changesError]);
  useEffect(() => {
    if (reader.state.status === 'unavailable' || reader.state.status === 'stale') {
      navigation.current.disposeCollections();
      setCreate(false);
    }
  }, [reader.state.status]);
  function label(tab: WikiTab) {
    if ((scopeChanged || authorizationLost) && tab.destination.kind === 'page') return 'Page';
    const selection = tab.destination;
    if (selection.kind !== 'page')
      return selection.kind === 'index'
        ? 'Brain index'
        : selection.kind === 'recent'
          ? 'Recent changes'
          : 'Graph view';
    return document?.page.entry.page_key === selection.pageKey
      ? document.page.entry.title
      : (catalog?.entries.find(entry => entry.page_key === selection.pageKey)?.title ??
        pageTitlesRef.current.get(selection.pageKey) ??
        'Page');
  }
  // Where the admin goes to act on the count, keeping the page being read as the way back.
  function openBrainReview() {
    const next = new URLSearchParams(params);
    next.set('view', 'brain');
    next.set('reader_return', `${location.pathname}${location.search}`);
    setParams(next, { replace: false });
  }
  if (!active) return null;
  const waiting = waitingBrainPages.total ?? 0;
  return (
    <div className={`wiki company-brain${panel ? ` show-${panel}` : ''}`} data-testid="wiki-panel">
      {waiting > 0 ? (
        // A standing count, not a transient message: it ends by acting on it, so it is not
        // dismissible (a session dismissal would hide the 211 again until the next load).
        <section className="company-brain-waiting" aria-label="Brain proposals waiting for review">
          <Banner
            tone="brand"
            dismissible={false}
            title={`${waiting} Brain ${waiting === 1 ? 'proposal is' : 'proposals are'} waiting for your review.`}
            message="They wait for your decision before they change Company Brain."
          >
            <Button
              label="Review Brain proposals"
              variant="secondary"
              size="sm"
              icon="none"
              onClick={openBrainReview}
            />
          </Banner>
        </section>
      ) : null}
      <div className="company-brain-mobile-controls">
        <Button
          label="Pages"
          ref={pagesButton}
          variant="secondary"
          size="sm"
          icon="none"
          onClick={() => setPanel(panel === 'pages' ? null : 'pages')}
        />
        <Button
          label={selected.kind === 'graph' ? 'Graph settings' : 'Links'}
          ref={linksButton}
          variant="secondary"
          size="sm"
          icon="none"
          onClick={() => setPanel(panel === 'links' ? null : 'links')}
        />
      </div>
      <div className="company-brain-layout">
        <CompanyBrainTree
          catalog={scopeChanged ? null : catalog}
          query={query}
          search={search}
          onSearch={typeSearch}
          onSubmitSearch={submitSearch}
          collapsed={collapsed}
          onCollapsed={setCollapsed}
          busy={catalogBusy}
          error={catalogError}
          selectedKey={pageDocument?.page.entry.page_key}
          view={selected.kind}
          onQuery={next => void loadLibrary(next)}
          onContinue={() => void loadCatalog(query, 'pages')}
          onContinueFacets={() => void loadCatalog(query, 'facets')}
          onOpen={open}
          onCreate={
            entitlements.isSuccess &&
            ['user', 'admin', 'superadmin'].includes(entitlements.data.role ?? '') &&
            !create &&
            scope &&
            !scopeChanged &&
            !authorizationLost &&
            !navigationError
              ? () => {
                  // The existing editor creates from the Brain index, as it always has.
                  if (selected.kind !== 'index') open({ kind: 'index' });
                  // The narrow drawer closes here, so Cancel returns to its Pages control.
                  createReturn.current = panel === 'pages' ? pagesButton.current : null;
                  createFocus.current = 'title';
                  setPanel(null);
                  setCreate(true);
                }
              : undefined
          }
          createRef={createButton}
          onClose={() => {
            setPanel(null);
            pagesButton.current?.focus();
          }}
          librarySearch={librarySearch}
        />
        <div className="company-brain-center">
          <WikiTabStrip
            tabs={tabs.tabs}
            activeId={tabs.activeId}
            labelFor={label}
            onActivate={id => tabAction({ type: 'activate', id })}
            onClose={id => tabAction({ type: 'close', id })}
            onNew={() => tabAction({ type: 'new-tab' })}
          />
          <WikiToolbar
            canBack={Boolean(currentTab.back.length)}
            canForward={Boolean(currentTab.forward.length)}
            onBack={() => tabAction({ type: 'back' })}
            onForward={() => tabAction({ type: 'forward' })}
          />
          <div
            className="company-brain-scroll"
            ref={scroll}
            onScroll={event =>
              dispatch({ type: 'scroll', position: event.currentTarget.scrollTop })
            }
            id={WIKI_TABPANEL_ID}
            role="tabpanel"
            aria-labelledby={wikiTabDomId(tabs.activeId)}
            aria-busy={reader.state.busy}
          >
            {navigationError || authorizationLost || scopeChanged || !scope ? (
              <EmptyState
                glyph="shield"
                title={navigationError ? 'Invalid page address' : 'Company Brain access'}
                body={
                  navigationError ||
                  (authorizationLost
                    ? 'Access changed. Start a fresh read to continue.'
                    : 'Checking your organization access.')
                }
              >
                <Button
                  label="Open library"
                  icon="none"
                  disabled={!scope}
                  onClick={() => {
                    setAuthorizationLost(false);
                    initialized.current = true;
                    void loadLibrary();
                    open({ kind: 'index' });
                  }}
                />
              </EmptyState>
            ) : (
              <>
                {selected.kind === 'page' && !document ? (
                  <section className="company-brain-document" role="status">
                    <h2 className="rb-type-page">
                      {reader.state.status === 'opening'
                        ? 'Opening page'
                        : reader.state.status === 'unreadable'
                          ? 'This page cannot be read'
                          : 'Company Brain page'}
                    </h2>
                    <p>{reader.state.message}</p>
                    {reader.state.status === 'opening' ? (
                      <Button
                        label="Cancel"
                        icon="none"
                        variant="secondary"
                        onClick={reader.cancel}
                      />
                    ) : (
                      <div className="company-brain-actions">
                        {/*
                          Only a stop that still has a longer attempt left reaches `limited`, so
                          Continue always changes something. A spent read is `unreadable` and
                          names its cause with one forward action instead.
                        */}
                        {reader.state.status === 'limited' ? (
                          <>
                            <Button
                              label="Continue opening"
                              icon="none"
                              onClick={reader.continueOpening}
                            />
                            <Button
                              label="Start again"
                              icon="none"
                              variant="secondary"
                              onClick={reader.reload}
                            />
                            <Button
                              label="Cancel"
                              icon="none"
                              variant="ghost"
                              onClick={reader.cancel}
                            />
                          </>
                        ) : (
                          <Button
                            label={reader.state.status === 'cancelled' ? 'Open page' : 'Reload'}
                            icon="refresh"
                            onClick={() => void reader.open(selected)}
                          />
                        )}
                      </div>
                    )}
                  </section>
                ) : null}
                {selected.kind === 'graph' ? (
                  <LibraryGraphWorkspace
                    scope={scope}
                    graph={libraryGraph}
                    view={graphView}
                    onView={setGraphView}
                    anchor={document}
                    context={reader.context}
                    contextDepth={reader.contextDepth}
                    linksBusy={reader.state.busy}
                    linksOperation={scopeChanged ? { phase: 'idle' } : reader.linksOperation}
                    libraryBusy={catalogBusy}
                    libraryError={catalogError}
                    onAroundMore={() => reader.loadLinks('graph', true)}
                    onOpen={next => open(next, true)}
                    browseFor={group => browseFilterFor(group, scopeChanged ? null : catalog)}
                    onBrowse={group => {
                      const classification = browseFilterFor(group, scopeChanged ? null : catalog);
                      if (!classification) return;
                      // Browse is the catalog's own read, filtered server-side to the
                      // population's measured classification, and the Pages rail shows it.
                      void loadLibrary({ ...query, classification });
                      setPanel('pages');
                    }}
                  />
                ) : (
                  <CompanyBrainDocument
                    document={pageDocument}
                    destination={selected}
                    catalog={scopeChanged ? null : catalog}
                    catalogBusy={catalogBusy}
                    catalogError={catalogError}
                    changes={changes}
                    onOpen={open}
                    onLoadChanges={() => void loadChanges()}
                    onLoadMoreIndex={() => void loadCatalog(query, 'pages')}
                    onAuthorityLoss={() => {
                      reader.clear();
                      disposeCollections();
                      setAuthorizationLost(true);
                    }}
                    busy={changesBusy}
                  />
                )}
                {changesBusy ? (
                  <p className="rb-type-meta" role="status">
                    <LoadingElapsed label="Loading recent changes" seconds={changesSeconds} />
                  </p>
                ) : null}
                {changesError ? (
                  <div
                    className="company-brain-error"
                    role="alert"
                    tabIndex={-1}
                    ref={changesAlert}
                  >
                    <p className="rb-type-body-sm">{changesError}</p>
                    <Button
                      label="Try again"
                      size="sm"
                      variant="secondary"
                      icon="refresh"
                      onClick={() => void loadChanges()}
                    />
                  </div>
                ) : null}
                {pageDocument ? (
                  <div className="company-brain-document-controls">
                    {needsScrollContent ? (
                      <p role="status">Load more content to return to your reading position.</p>
                    ) : null}
                    {!pageDocument.page.content_window.complete ? (
                      <Button
                        label={
                          pageDocument.page.content.kind === 'native_brain' &&
                          pageDocument.page.content.revision_reason
                            ? 'Load more revision details'
                            : 'Load more content'
                        }
                        icon="none"
                        disabled={reader.state.busy}
                        onClick={reader.loadMore}
                      />
                    ) : null}
                    <Button
                      label="Read history"
                      variant="secondary"
                      icon="none"
                      disabled={reader.state.busy}
                      onClick={() => reader.loadHistory()}
                    />
                    {reader.historyChoicesOpen &&
                    pageDocument.page.content.kind === 'accepted_claims' ? (
                      <fieldset ref={historyChoices} style={{ minWidth: 0 }}>
                        <legend className="rb-type-body-sm">
                          Choose a statement to read its history
                        </legend>
                        {pageDocument.page.content.statements.map(statement => (
                          <Button
                            key={statement.revision.revision_id}
                            label={statement.text}
                            style={{ whiteSpace: 'normal', height: 'auto', textAlign: 'left' }}
                            variant="secondary"
                            icon="none"
                            aria-pressed={
                              reader.historyClaim?.revision_id === statement.revision.revision_id
                            }
                            disabled={reader.state.busy}
                            onClick={() => reader.loadHistory(false, statement.revision)}
                          />
                        ))}
                      </fieldset>
                    ) : null}
                    {reader.auxiliaryError ? <p role="alert">{reader.auxiliaryError}</p> : null}
                    {reader.history ? (
                      <BrainPageHistory
                        history={reader.history}
                        pageKey={pageDocument.page.entry.page_key}
                        busy={reader.state.busy}
                        onMore={() => reader.loadHistory(true)}
                        onOpen={open}
                      />
                    ) : null}
                  </div>
                ) : null}
                <CompanyBrainPageActions
                  key={`${scope}:${tabs.activeId}:${routeKey}:${reader.epoch}`}
                  document={pageDocument}
                  canManage={canManage}
                  create={create}
                  onCreateClose={() => {
                    // Saving or opening a conflict navigates next, which clears this in begin().
                    createFocus.current = 'return';
                    setCreate(false);
                  }}
                  onOpen={open}
                  onReload={reader.reload}
                />
              </>
            )}
          </div>
        </div>
        <CompanyBrainContextRail
          document={selected.kind === 'graph' ? document : pageDocument}
          context={scopeChanged ? null : reader.context}
          busy={reader.state.busy}
          onLoad={reader.loadLinks}
          linksOperation={scopeChanged ? { phase: 'idle' } : reader.linksOperation}
          onRetryLinks={reader.retryLinks}
          pageNeighbors={
            // A page's own connections, bounded and page-scoped: every count the page
            // states must have rows behind it, and the library-wide graph cannot answer
            // for a page whose edges sit outside its window.
            pageDocument && !scopeChanged ? (
              <ConnectedPages
                key={pageDocument.page.entry.page_key}
                pageKey={pageDocument.page.entry.page_key}
                onOpen={open}
              />
            ) : null
          }
          onOpen={selected.kind === 'graph' ? next => open(next, true) : open}
          scope={scope}
          drawerOpen={panel === 'links'}
          graph={{
            controller: libraryGraph,
            view: graphView,
            onView: setGraphView,
            onAround: depth => reader.loadLinks('graph', false, depth),
            contextDepth: reader.contextDepth,
            onAuthorityLoss: () => accessChanged.current(),
          }}
          showGraphSettings={selected.kind === 'graph' && !scopeChanged}
          library={scopeChanged ? null : catalog}
          onShowGraph={() => open({ kind: 'graph' })}
          onClose={() => {
            setPanel(null);
            linksButton.current?.focus();
          }}
        />
      </div>
    </div>
  );
}
