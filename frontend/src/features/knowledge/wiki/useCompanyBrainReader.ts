import { ApiClientError } from '@/data/apiClient';
import { useEffect, useRef, useState } from 'react';
import {
  appendWindow,
  appendOutgoing,
  destinationKey,
  EMPTY_READER,
  FIRST_READ_REQUESTS,
  limitMessage,
  READ_CONTINUATIONS,
  readBudgetMs,
  resolvedSelector,
  revisionCompositionKey,
  sameWindow,
  unreadableMessage,
  validateSelectedPage,
  type PageDestination,
  type ReaderAttempt,
  type ReaderContext,
  type ReaderDocument,
  type ReaderLimitCause,
  type ReaderState,
  type VerificationCheckpoint,
} from './companyBrainReaderState';
import {
  CatalogProtocolError,
  isEntityReferenceAddress,
  fetchWikiCatalogHistory,
  fetchWikiCatalogLinks,
  fetchWikiCatalogPage,
  resolveWikiCatalogPage,
} from './wikiCatalogAdapter';
import type { HistoryPage, LinkPage, PageReadState, RevisionRef } from './wikiCatalogContracts';

type HistoryClaim = Extract<RevisionRef, { kind: 'accepted_claim' }>;
type HistoryTarget = { pageKey: string; claim: HistoryClaim | null };

export type LinkDirection = 'incoming' | 'outgoing' | 'graph';
/** Three consecutive failures of the identical links request withdraw its Retry. */
export const LINKS_RETRY_LIMIT = 3;
/**
 * The state of the one explicit links request (backlinks, outgoing, local graph or Around).
 * A failure is its own state, never an empty result and never the content `auxiliaryError`.
 */
export type LinksOperation =
  | { phase: 'idle' }
  | { phase: 'loading'; direction: LinkDirection; depth: 1 | 2; step: 'first' | 'continuation' }
  | {
      phase: 'failed';
      direction: LinkDirection;
      depth: 1 | 2;
      step: 'first' | 'continuation';
      /** Null when the library gave no answer at all. */
      httpStatus: number | null;
      /** Consecutive failures of this identical request. */
      attempt: number;
      retry: boolean;
      /** Validated links from before the failure are still shown. */
      retained: boolean;
    };
const LINKS_IDLE: LinksOperation = { phase: 'idle' };
/**
 * One explicit links request, captured whole: a retry sends exactly this, never a request
 * recomputed from whatever the document has grown into since.
 */
type LinksRequest = {
  direction: LinkDirection;
  /** The chain's depth: a continuation keeps the depth it began with. */
  depth: 1 | 2;
  step: 'first' | 'continuation';
  /** The admitted content windows this request is bound to. */
  sources: PageReadState[];
  /** The answer a continuation continues from; its cursor and read state are the request's. */
  previous: LinkPage | null;
};

export function useCompanyBrainReader(scope: string | null) {
  const [state, setState] = useState<ReaderState>(EMPTY_READER);
  const [history, setHistory] = useState<HistoryPage | null>(null);
  const [historyChoicesOpen, setHistoryChoicesOpen] = useState(false);
  const historyTarget = useRef<HistoryTarget | null>(null);
  const [context, setContext] = useState<ReaderContext | null>(null);
  // The depth of the loaded link context; a continuation always reuses its chain's depth.
  const [contextDepth, setContextDepth] = useState<1 | 2>(1);
  const [auxiliaryError, setAuxiliaryError] = useState('');
  const [linksOperation, setLinksOperation] = useState<LinksOperation>(LINKS_IDLE);
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const generation = useRef(0);
  const attempt = useRef<ReaderAttempt | null>(null);
  const checkpoint = useRef<VerificationCheckpoint | null>(null);
  const selected = useRef<PageDestination | null>(null);
  const documentRef = useRef<ReaderDocument | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const busy = useRef(false);
  // Continuations already spent on the current read; a fresh open starts again at zero.
  const continuations = useRef(0);
  const requestAbort = useRef<AbortController | null>(null);
  const linkSources = useRef<PageReadState[]>([]);
  const historyCursors = useRef(new Set<string>());
  const linkCursors = useRef(new Set<string>());
  const linkDirection = useRef<LinkDirection>('incoming');
  const linkDepth = useRef<1 | 2>(1);
  /** The request a failed links read repeats, and how often that same request has failed. */
  const lastLinks = useRef<{ request: LinksRequest; chain: number } | null>(null);
  // Which links chain is current: a first read starts a new one, so a request captured
  // from an older chain can never be repeated.
  const linkChain = useRef(0);
  const linkFailure = useRef<{ key: string; count: number } | null>(null);

  function invalidate() {
    generation.current += 1;
    const pending = attempt.current;
    attempt.current = null;
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    busy.current = false;
    pending?.controller.abort();
    requestAbort.current?.abort();
    requestAbort.current = null;
  }
  function clearSensitive() {
    checkpoint.current = null;
    documentRef.current = null;
    linkSources.current = [];
    historyCursors.current.clear();
    linkCursors.current.clear();
    setHistory(null);
    historyTarget.current = null;
    setHistoryChoicesOpen(false);
    setContext(null);
    setAuxiliaryError('');
    setLinksOperation(LINKS_IDLE);
    lastLinks.current = null;
    linkFailure.current = null;
    linkChain.current += 1;
  }
  function stop(status: ReaderState['status'], message = '', keepCheckpoint = false) {
    invalidate();
    if (!keepCheckpoint) clearSensitive();
    setState({ status, message, document: null, busy: false });
  }
  function failed(error: unknown) {
    if (error instanceof ApiClientError && [401, 403, 404].includes(error.status)) {
      stop('unavailable', 'This page is unavailable for your current access.');
    } else if (
      error instanceof CatalogProtocolError ||
      (error instanceof ApiClientError && error.status === 409)
    ) {
      stop(
        'stale',
        'This page changed or its read could not be verified. Reload the same selection.'
      );
    } else if (error instanceof ApiClientError && error.status === 429) {
      stop('error', 'Too many requests. Try opening this page again later.');
    } else if (error instanceof ApiClientError) {
      // Name the answer that stopped the read; a generic failure hides the cause.
      stop(
        'error',
        `This page could not be loaded: the library answered HTTP ${error.status}. Nothing was changed.`
      );
    } else {
      stop(
        'error',
        'This page could not be loaded: the library did not answer. Nothing was changed.'
      );
    }
  }
  /**
   * Stop a bounded read short. While a continuation is left the reader says what a longer
   * attempt changes; once they are spent it reports the page unreadable and names the
   * cause, so the reader never offers a Continue that repeats the same race.
   */
  function limit(cause: ReaderLimitCause) {
    const spent = continuations.current;
    if (spent < READ_CONTINUATIONS) stop('limited', limitMessage(cause, spent), true);
    else stop('unreadable', unreadableMessage(cause, spent), false);
  }
  useEffect(() => {
    continuations.current = 0;
    invalidate();
    clearSensitive();
    setState(EMPTY_READER);
    return () => {
      invalidate();
      checkpoint.current = null;
      documentRef.current = null;
      linkSources.current = [];
    };
  }, [scope]);

  /**
   * Run one read of `selector`. `continuation` is the spent-continuation count this attempt
   * carries, and only `continueOpening` may pass one: a fresh open always gets the first
   * bound, so no navigation path (a graph node, a tree row, a deep link) can inherit a longer
   * read from whatever the reader happened to be doing before it.
   */
  async function runRead(selector: PageDestination, continuation: number | null) {
    if (
      !scope ||
      (busy.current &&
        selected.current &&
        destinationKey(selected.current) === destinationKey(selector))
    )
      return;
    const saved = continuation === null ? null : checkpoint.current;
    invalidate();
    clearSensitive();
    selected.current = selector;
    const spent = continuation ?? 0;
    continuations.current = spent;
    const startedAt = performance.now();
    const current: ReaderAttempt = {
      id: generation.current,
      generation: generation.current,
      selector: saved?.selector ?? selector,
      startedAt,
      deadline: startedAt + readBudgetMs(spent),
      requestCount: 0,
      controller: new AbortController(),
      phase:
        saved?.phase ??
        ((selector.addressKind && selector.addressKind !== 'page_key') ||
        selector.pageKey.startsWith('entity:') ||
        isEntityReferenceAddress(selector.pageKey)
          ? 'resolve'
          : 'read'),
      checkpoint: saved,
      seenCursors: new Set(saved ? [saved.cursor] : []),
    };
    checkpoint.current = saved;
    attempt.current = current;
    busy.current = true;
    const identity = scope;
    const active = () =>
      attempt.current === current &&
      current.generation === generation.current &&
      scopeRef.current === identity &&
      !current.controller.signal.aborted;
    const withinDeadline = () => {
      if (!active()) return false;
      if (performance.now() >= current.deadline) {
        limit('deadline');
        return false;
      }
      return true;
    };
    timer.current = setTimeout(() => {
      if (active()) limit('deadline');
    }, readBudgetMs(spent));
    setState({ status: 'opening', message: 'Opening page', document: null, busy: true });
    try {
      while (current.requestCount < FIRST_READ_REQUESTS && withinDeadline()) {
        current.requestCount += 1;
        const seed = current.checkpoint;
        const options = {
          signal: current.controller.signal,
          cursor: seed?.cursor,
          expectedState: seed ? { scope_token: seed.scope_token } : undefined,
        };
        if (current.phase === 'resolve') {
          const result = await resolveWikiCatalogPage(
            current.selector.pageKey,
            current.selector.addressKind,
            options
          );
          if (!withinDeadline()) return;
          if (result.status === 'resolved') {
            current.selector = resolvedSelector(current.selector, result);
            selected.current = current.selector;
            if (!withinDeadline()) return;
            current.phase = 'read';
            current.checkpoint = null;
            checkpoint.current = null;
            current.seenCursors.clear();
            continue;
          }
          if (current.seenCursors.has(result.next_cursor))
            throw new CatalogProtocolError('resolve.cursor');
          current.seenCursors.add(result.next_cursor);
          current.checkpoint = {
            phase: 'resolve',
            selector: current.selector,
            cursor: result.next_cursor,
            scope_token: result.scope_token,
          };
        } else {
          const result = await fetchWikiCatalogPage(current.selector.pageKey, {
            ...options,
            revision: current.selector.revision ?? undefined,
          });
          if (!withinDeadline()) return;
          if (result.status === 'readable') {
            validateSelectedPage(current.selector, result);
            const document = appendWindow(null, result);
            if (!withinDeadline()) return;
            documentRef.current = document;
            selected.current = current.selector;
            checkpoint.current = null;
            invalidate();
            setState({
              status: result.content_window.complete ? 'delivery_complete' : 'readable_partial',
              message: '',
              document,
              busy: false,
            });
            return;
          }
          if (current.seenCursors.has(result.next_cursor))
            throw new CatalogProtocolError('reader.cursor');
          current.seenCursors.add(result.next_cursor);
          current.checkpoint = {
            phase: 'read',
            selector: current.selector,
            cursor: result.next_cursor,
            scope_token: result.scope_token,
          };
        }
        if (!withinDeadline()) return;
        checkpoint.current = current.checkpoint;
      }
      if (withinDeadline()) limit('requests');
    } catch (error) {
      if (active()) failed(error);
    }
  }
  /** A first read. It never carries a continuation, whatever the reader did before. */
  function open(selector: PageDestination) {
    return runRead(selector, null);
  }

  async function runExplicit(
    operation: (signal: AbortSignal) => Promise<void>,
    onFailure?: (error: unknown) => void
  ) {
    if (busy.current || !scope || !documentRef.current) return;
    busy.current = true;
    const controller = new AbortController();
    requestAbort.current = controller;
    const epoch = generation.current;
    const identity = scope;
    setState(value => ({ ...value, busy: true }));
    setAuxiliaryError('');
    try {
      await operation(controller.signal);
    } catch (error) {
      if (
        generation.current !== epoch ||
        scopeRef.current !== identity ||
        controller.signal.aborted
      )
        return;
      if (
        error instanceof CatalogProtocolError ||
        (error instanceof ApiClientError && [401, 403, 404, 409].includes(error.status))
      )
        failed(error);
      else if (onFailure) onFailure(error);
      else
        setAuxiliaryError(
          'The requested continuation could not be loaded. Your displayed content is still partial; retry explicitly.'
        );
    } finally {
      if (
        generation.current === epoch &&
        scopeRef.current === identity &&
        !controller.signal.aborted
      ) {
        busy.current = false;
        requestAbort.current = null;
        setState(value => ({ ...value, busy: false }));
      }
    }
  }
  const stillCurrent = (signal: AbortSignal, document: ReaderDocument) =>
    !signal.aborted && scopeRef.current === scope && documentRef.current === document;
  function loadMore() {
    const document = documentRef.current;
    const selector = selected.current;
    if (!document || !selector || document.page.content_window.complete) return;
    const cursor = document.page.content_window.next_cursor;
    if (!cursor) return;
    void runExplicit(async signal => {
      const result = await fetchWikiCatalogPage(selector.pageKey, {
        signal,
        revision: selector.revision ?? undefined,
        cursor,
        expectedState: document.windows.at(-1)!.state,
      });
      if (!stillCurrent(signal, document)) return;
      if (result.status !== 'readable')
        throw new CatalogProtocolError('reader.pending_after_content');
      validateSelectedPage(selector, result);
      if (result.content_window.next_cursor === cursor)
        throw new CatalogProtocolError('reader.cursor');
      const next = appendWindow(document, result);
      documentRef.current = next;
      setState({
        status: result.content_window.complete ? 'delivery_complete' : 'readable_partial',
        document: next,
        message: '',
        busy: true,
      });
    });
  }
  function loadHistory(more = false, claim?: HistoryClaim) {
    const document = documentRef.current;
    if (!document || busy.current) return;
    // Only a displayed statement may initiate a new explicit projection selection.
    if (
      claim &&
      (document.page.content.kind !== 'accepted_claims' ||
        !document.page.content.statements.some(
          row => row.revision.revision_id === claim.revision_id
        ))
    )
      return;
    const revision = document.page.displayed_revision;
    const target: HistoryTarget =
      historyTarget.current && !claim
        ? historyTarget.current
        : {
            pageKey: document.page.entry.page_key,
            claim:
              claim ??
              (selected.current?.focusClaim
                ? { kind: 'accepted_claim', revision_id: selected.current.focusClaim }
                : revision.kind === 'accepted_claim'
                  ? revision
                  : null),
          };
    if (document.page.history_scope === 'claim_projection' && !target.claim) {
      setHistoryChoicesOpen(true);
      return;
    }
    const previous = more ? history : null;
    if (more && (!previous || previous.pagination.complete)) return;
    if (!more) {
      historyCursors.current.clear();
      setHistory(null);
      historyTarget.current = target;
    }
    void runExplicit(async signal => {
      const result = await fetchWikiCatalogHistory(target.pageKey, {
        signal,
        claimRevisionId: target.claim?.revision_id,
        cursor: previous?.pagination.next_cursor ?? undefined,
        expectedState: previous?.read_state,
      });
      if (!stillCurrent(signal, document) || historyTarget.current !== target) return;
      if (previous?.pagination.next_cursor)
        historyCursors.current.add(previous.pagination.next_cursor);
      if (
        result.read_state.purpose !== 'history' ||
        (previous &&
          (previous.read_state.query_hash !== result.read_state.query_hash ||
            previous.scope !== result.scope)) ||
        (result.pagination.next_cursor && historyCursors.current.has(result.pagination.next_cursor))
      )
        throw new CatalogProtocolError('history.continuation');
      setHistory({ ...result, entries: [...(previous?.entries ?? []), ...result.entries] });
    });
  }
  /**
   * One fresh explicit links read: it builds its request from the document as it is now and
   * starts the failure count again. Only `retryLinks` repeats a request unchanged.
   */
  function runLinks(direction: LinkDirection, more: boolean, depth: 1 | 2) {
    const document = documentRef.current;
    if (!document || busy.current) return;
    if (document.windows.length > 50) {
      setAuxiliaryError(
        'This page has more than 50 loaded content windows, so its links cannot be combined into one request. Open a narrower page to check its links.'
      );
      return;
    }
    const previous = more && linkDirection.current === direction ? (context?.latest ?? null) : null;
    if (more && (!previous || previous.pagination.complete)) return;
    linkFailure.current = null;
    // A new depth starts a fresh chain; a continuation keeps the depth it began with.
    sendLinks({
      direction,
      depth: previous ? linkDepth.current : depth,
      step: previous ? 'continuation' : 'first',
      sources: previous ? linkSources.current : document.windows.map(window => window.state),
      previous,
    });
  }
  /**
   * Send one captured request. A retry passes the stored request unchanged, so its sources,
   * cursor and expected state are the failed request's, not the document's as it is now.
   */
  function sendLinks(request: LinksRequest) {
    const document = documentRef.current;
    if (!document || busy.current) return;
    const { direction, depth: chainDepth, step, sources, previous } = request;
    if (!previous) {
      // A first read starts its own chain: nothing of another chain's cursor or sources is
      // reused. The readable document and its embedded outgoing windows stay as they are
      // until a first outgoing read succeeds and replaces them.
      linkCursors.current.clear();
      linkSources.current = [];
      linkChain.current += 1;
      setContext(null);
    }
    const retained = Boolean(previous) || (direction === 'outgoing' && Boolean(document.outgoing));
    const currentDocument = document;
    lastLinks.current = { request, chain: linkChain.current };
    void runExplicit(
      async signal => {
        setLinksOperation({ phase: 'loading', direction, depth: chainDepth, step });
        const result = await fetchWikiCatalogLinks(
          sources.map(source => source.page_key),
          {
            signal,
            direction,
            depth: chainDepth,
            sourceStates: sources,
            expectedState: previous?.read_state,
            cursor: previous?.pagination.next_cursor ?? undefined,
          }
        );
        if (!stillCurrent(signal, currentDocument)) return;
        if (
          result.direction !== direction ||
          result.read_state.kind !== 'batch_links' ||
          result.read_state.sources.length !== sources.length ||
          result.read_state.sources.some(
            (source, i) => !sameWindow(sources[i], { ...sources[i], ...source })
          )
        )
          throw new CatalogProtocolError('links.sources');
        if (previous?.pagination.next_cursor)
          linkCursors.current.add(previous.pagination.next_cursor);
        if (
          (previous &&
            (result.read_state.library_fingerprint !== previous.read_state.library_fingerprint ||
              previous.read_state.kind !== 'batch_links' ||
              result.read_state.query_hash !== previous.read_state.query_hash)) ||
          (result.pagination.next_cursor && linkCursors.current.has(result.pagination.next_cursor))
        )
          throw new CatalogProtocolError('links.continuation');
        if (
          direction === 'incoming' &&
          result.links.some(
            link =>
              !sources.some(
                source =>
                  link.target_page_key === source.page_key &&
                  link.target_revision &&
                  revisionCompositionKey(link.target_revision) ===
                    revisionCompositionKey(source.displayed_revision)
              )
          )
        )
          throw new CatalogProtocolError('links.target');
        if (direction === 'outgoing') {
          const next = appendOutgoing(currentDocument, result, Boolean(previous));
          documentRef.current = next;
          setState(value => ({ ...value, document: next }));
        }
        linkSources.current = sources;
        linkDirection.current = direction;
        linkDepth.current = chainDepth;
        setContextDepth(chainDepth);
        setContext({
          latest: result,
          pages: [...(previous ? (context?.pages ?? []) : []), result],
        });
        linkFailure.current = null;
        setLinksOperation(LINKS_IDLE);
      },
      error => {
        const key = `${direction}:${chainDepth}:${step}`;
        const count = linkFailure.current?.key === key ? linkFailure.current.count + 1 : 1;
        linkFailure.current = { key, count };
        setLinksOperation({
          phase: 'failed',
          direction,
          depth: chainDepth,
          step,
          httpStatus: error instanceof ApiClientError ? error.status : null,
          attempt: count,
          retry: count < LINKS_RETRY_LIMIT,
          retained,
        });
      }
    );
  }
  function loadLinks(direction: LinkDirection, more = false, depth: 1 | 2 = 1) {
    runLinks(direction, more, depth);
  }
  /**
   * Whether the failed request can still be sent as it was. A continuation needs its own
   * chain and the answer it continues from; a first read needs its sources to still be the
   * leading windows of the displayed document. Windows added after the failure do not
   * change that: the request stays the one the library already saw.
   */
  function repeatable(last: NonNullable<typeof lastLinks.current>, document: ReaderDocument) {
    const { previous, sources } = last.request;
    if (previous) return last.chain === linkChain.current && context?.latest === previous;
    return (
      sources.length <= document.windows.length &&
      sources.every((source, i) => sameWindow(document.windows[i].state, source))
    );
  }
  /** The identical request again: same direction, depth, sources, cursor and expected state. */
  function retryLinks() {
    const last = lastLinks.current;
    const document = documentRef.current;
    if (linksOperation.phase !== 'failed' || !linksOperation.retry || !last || !document) return;
    if (!repeatable(last, document)) {
      // What the failed request was bound to is gone: say so and clear it, never send a
      // different request in its place.
      lastLinks.current = null;
      linkFailure.current = null;
      setLinksOperation(LINKS_IDLE);
      setAuxiliaryError(
        'The page changed after this request failed, so it was not repeated. Load the links again.'
      );
      return;
    }
    sendLinks(last.request);
  }
  return {
    state,
    history,
    historyChoicesOpen,
    historyClaim: historyTarget.current?.claim ?? null,
    context,
    contextDepth,
    auxiliaryError,
    linksOperation,
    open,
    loadMore,
    loadHistory,
    loadLinks,
    retryLinks,
    cancel: () => {
      continuations.current = 0;
      stop('cancelled', 'Opening cancelled.');
    },
    clear: () => {
      continuations.current = 0;
      stop('idle');
    },
    reload: () => {
      if (selected.current) void open(selected.current);
    },
    continueOpening: () => {
      // The budget is spent: a further continuation would repeat the race that just failed.
      if (selected.current && continuations.current < READ_CONTINUATIONS)
        void runRead(selected.current, continuations.current + 1);
    },
    selector: selected.current,
    epoch: generation.current,
  };
}
