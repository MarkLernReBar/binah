import { ApiClientError } from '@/data/apiClient';
import { useEffect, useRef, useState } from 'react';
import { isAuthorityLoss } from './catalogAuthority';
import {
  CatalogProtocolError,
  fetchWikiGraphPreview,
  fetchWikiLibraryGraph,
} from './wikiCatalogAdapter';
import { readBudgetMs } from './companyBrainReaderState';
import { equalRevision, type CatalogEntry } from './wikiCatalogContracts';
import type { LibraryCoverage, LibraryEdge, LibraryGraphPage } from './wikiLibraryGraphContracts';
import type { GraphPreview } from './wikiGraphPreviewContracts';

/**
 * One bounded batch of the library graph read: at most this many sequential requests
 * inside one deadline, after which more pages wait for an explicit action. These are
 * routine UX request bounds that keep a visit from walking a large library on its own;
 * they are not performance or benchmark targets. The deadline covers the whole batch, not
 * each request, and every request in a batch aborts when it passes.
 *
 * The first batch gets the reader's second read level (20 s). One explicit retry after a
 * batch that validated nothing gets its third (40 s). A batch that validated any window is
 * progress, not a failure, so it consumes no attempt and the next batch starts at 20 s.
 */
export const GRAPH_AUTO_REQUESTS = 8;
export const GRAPH_BUDGETS_MS = [readBudgetMs(1), readBudgetMs(2)] as const;
/**
 * How long the walk waits for the bounded preview before starting without it.
 *
 * The client cannot know whether a preview carries `groups` before the preview answers,
 * and a folded preview must not start the cursor walk behind the reader's back. So the
 * walk waits this short window -- never the preview's own 20 s read budget -- and a
 * preview that fails or times out releases the walk immediately.
 */
export const GRAPH_PREVIEW_WAIT_MS = 4_000;

export type LibraryGraphStatus =
  | 'idle'
  | 'loading'
  | 'limited'
  | 'complete'
  | 'cancelled'
  | 'error'
  | 'stale';
export type LibraryGraphSnapshot = { nodes: CatalogEntry[]; edges: LibraryEdge[] };
/** Why a batch stopped. Authority and protocol loss clear the data; the others keep it. */
export type LibraryGraphStopCause =
  | 'deadline'
  | 'transport'
  | 'request_limit'
  | 'cancelled'
  | 'rejected'
  | 'authority_changed';
/** What the one visible recovery action does; the views read this, never the message. */
export type LibraryGraphRecovery = 'continue' | 'retry' | 'reload' | 'none';
export type LibraryGraphStop = {
  cause: LibraryGraphStopCause;
  recovery: LibraryGraphRecovery;
  /** A validated window, whatever its node count, has arrived in this chain. */
  answered: boolean;
  /** Consecutive zero-progress batches consumed so far (0 after progress). */
  attempt: number;
  attempts: number;
  /** The deadline of the next explicit batch; null once the attempts are spent. */
  nextBudgetMs: number | null;
};
export type LibraryGraphState = LibraryGraphSnapshot & {
  status: LibraryGraphStatus;
  message: string;
  /** Null while loading, idle or complete. */
  stop: LibraryGraphStop | null;
  /** Unresolved or ambiguous mentions: counted, never drawn. */
  opaque: LibraryEdge[];
  /** Resolved edges whose target page has not been loaded yet: withheld everywhere. */
  pending: number;
  coverage: LibraryCoverage | null;
  /** The validated data as of the last finished batch; the reduced-motion canvas draws this. */
  settled: LibraryGraphSnapshot;
  /**
   * The bounded aggregate read that paints first. One request, hard caps, labels and
   * adjacency only. It is replaced by the walk's own data once that data exists; a
   * failure here is silent, because the walk is still the surface's fallback.
   */
  preview: GraphPreview | null;
  /** `unavailable` means the preview did not answer; enrichment proceeds regardless. */
  previewStatus: 'idle' | 'loading' | 'ready' | 'unavailable';
  /** Increments whenever the graph is disposed, so dependent views remount. */
  epoch: number;
};
const seconds = (ms: number) => `${ms / 1000} seconds`;
export const LIBRARY_GRAPH_MESSAGES = {
  limited: 'More of the library remains. Load more pages to continue.',
  /** A folded first view already stands for the whole library; more pages wait for a click. */
  folded:
    'This first view folds the largest populations into groups. Load more pages to read the rest of the library.',
  cancelled: 'Loading stopped. The pages loaded so far are kept.',
  changed: 'The library changed while the graph was loading. Nothing was mixed.',
  expired: 'This graph read expired or your access changed. Nothing was mixed.',
  rejected: 'The graph request was rejected.',
  /** Progress was made, then the deadline passed: what loaded is kept, more remains. */
  progressDeadline: (budgetMs: number) =>
    `The graph read reached its ${seconds(budgetMs)} limit. The pages loaded so far are kept and more of the library remains.`,
  progressTransport:
    'The graph read was interrupted. The pages loaded so far are kept and more of the library remains.',
  /** Nothing validated in this batch: say so without claiming any page belongs to the graph. */
  noAnswer: (budgetMs: number, answered: boolean) =>
    answered
      ? `The graph made no further progress within ${seconds(budgetMs)}. The pages loaded earlier are kept.`
      : `The graph did not answer within ${seconds(budgetMs)}. No graph page has loaded yet.`,
  noTransport: (answered: boolean) =>
    answered
      ? 'The graph made no further progress: the library did not answer. The pages loaded earlier are kept.'
      : 'The graph did not load: the library did not answer. No graph page has loaded yet.',
  exhausted: (answered: boolean) =>
    `The graph gave no answer after ${GRAPH_BUDGETS_MS.length} attempts (${GRAPH_BUDGETS_MS.map(seconds).join(' and ')}). ${
      answered ? 'The pages loaded earlier are kept. ' : 'No graph page has loaded. '
    }Reload the graph to start again.`,
} as const;
/** An edge's identity is the whole edge, so origin and basis keep relationships distinct. */
export function libraryEdgeKey(edge: LibraryEdge): string {
  return JSON.stringify(edge);
}
const EMPTY: LibraryGraphSnapshot = { nodes: [], edges: [] };
function emptyState(
  epoch: number,
  status: LibraryGraphStatus = 'idle',
  message = '',
  stop: LibraryGraphStop | null = null
) {
  return {
    ...EMPTY,
    status,
    message,
    stop,
    opaque: [],
    pending: 0,
    coverage: null,
    settled: EMPTY,
    preview: null,
    previewStatus: 'idle',
    epoch,
  } satisfies LibraryGraphState;
}
type Chain = {
  queryHash: string | null;
  cursor: string | null;
  complete: boolean;
  /** Validated windows folded into this chain, whatever their node count. */
  windows: number;
  seen: Set<string>;
  nodes: Map<string, CatalogEntry>;
  edges: Map<string, LibraryEdge>;
  opaque: Map<string, LibraryEdge>;
  pending: Map<string, LibraryEdge>;
  emitted: { nodes: number; edges: number };
  coverage: LibraryCoverage | null;
};
function freshChain(): Chain {
  return {
    queryHash: null,
    cursor: null,
    complete: false,
    windows: 0,
    seen: new Set(),
    nodes: new Map(),
    edges: new Map(),
    opaque: new Map(),
    pending: new Map(),
    emitted: { nodes: 0, edges: 0 },
    coverage: null,
  };
}
/** Fold one validated window into the chain, or throw without a partial merge being shown. */
function accept(chain: Chain, page: LibraryGraphPage, cursor: string | null): void {
  if (cursor) chain.seen.add(cursor);
  const next = page.pagination.next_cursor;
  if (
    (chain.queryHash !== null && chain.queryHash !== page.read_state.query_hash) ||
    (next !== null && chain.seen.has(next))
  )
    throw new CatalogProtocolError('library_graph.continuation');
  chain.queryHash = page.read_state.query_hash;
  if (next) chain.seen.add(next);
  chain.emitted.nodes += page.nodes.length;
  chain.emitted.edges += page.edges.length;
  if (
    page.coverage.nodes_loaded !== chain.emitted.nodes ||
    page.coverage.edges_loaded !== chain.emitted.edges
  )
    throw new CatalogProtocolError('library_graph.coverage');
  for (const node of page.nodes) {
    if (chain.nodes.has(node.page_key)) throw new CatalogProtocolError('library_graph.nodes');
    chain.nodes.set(node.page_key, node);
    for (const [key, edge] of chain.pending) {
      if (edge.target_page_key !== node.page_key) continue;
      if (!edge.target_revision || !equalRevision(edge.target_revision, node.revision))
        throw new CatalogProtocolError('library_graph.target');
      chain.pending.delete(key);
      chain.edges.set(key, edge);
    }
  }
  for (const edge of page.edges) {
    const key = libraryEdgeKey(edge);
    const source = chain.nodes.get(edge.source_page_key);
    if (!source || !equalRevision(source.revision, edge.source_revision))
      throw new CatalogProtocolError('library_graph.source');
    if (edge.resolution !== 'resolved' || edge.target_page_key === null) {
      chain.opaque.set(key, edge);
      continue;
    }
    const target = chain.nodes.get(edge.target_page_key);
    if (!target) {
      chain.pending.set(key, edge);
      continue;
    }
    if (!edge.target_revision || !equalRevision(edge.target_revision, target.revision))
      throw new CatalogProtocolError('library_graph.target');
    chain.edges.set(key, edge);
  }
  chain.coverage = page.coverage;
  chain.windows += 1;
  if (page.pagination.complete) {
    if (chain.pending.size) throw new CatalogProtocolError('library_graph.closure');
    chain.complete = true;
    chain.cursor = null;
  } else chain.cursor = next;
}

const ATTEMPTS = GRAPH_BUDGETS_MS.length;
const lost = (cause: LibraryGraphStopCause): LibraryGraphStop => ({
  cause,
  recovery: 'reload',
  answered: false,
  attempt: 0,
  attempts: ATTEMPTS,
  nextBudgetMs: null,
});

/**
 * The one owner of the whole-library graph collection for a scope. Data lives for the
 * scope's lifetime (it survives switching to page tabs); `clear` disposes it on every
 * authority loss. Nothing retries on its own: every batch after the first is an explicit
 * `loadMore`, `retry` or `reload`, and `stop.recovery` names which one applies.
 */
export function useCompanyBrainLibraryGraph(
  scope: string | null,
  options: { onAuthorityLoss: () => void }
) {
  const [state, setState] = useState<LibraryGraphState>(() => emptyState(0));
  const scopeRef = useRef(scope);
  scopeRef.current = scope;
  const lossRef = useRef(options.onAuthorityLoss);
  lossRef.current = options.onAuthorityLoss;
  const generation = useRef(0);
  const epoch = useRef(0);
  const status = useRef<LibraryGraphStatus>('idle');
  const stopRef = useRef<LibraryGraphStop | null>(null);
  /** Consecutive batches that validated nothing; progress, reload and a scope change reset it. */
  const failures = useRef(0);
  const chain = useRef<Chain | null>(null);
  const controller = useRef<AbortController | null>(null);
  const previewController = useRef<AbortController | null>(null);
  /** Set as soon as the preview starts, so `ensure` opens the visit exactly once. */
  const opened = useRef(false);
  /**
   * Set while `open()`'s fallback watch owns the running batch, and cleared by every
   * explicit batch. A folded payload that answers after that window closes is the reader's
   * first view, so it adopts the walk's chain instead of being overwritten by it.
   */
  const autoStarted = useRef(false);

  function stopRequests() {
    generation.current += 1;
    controller.current?.abort();
    controller.current = null;
    previewController.current?.abort();
    previewController.current = null;
  }
  function reset(
    next: LibraryGraphStatus = 'idle',
    message = '',
    stop: LibraryGraphStop | null = null
  ) {
    stopRequests();
    chain.current = null;
    opened.current = false;
    autoStarted.current = false;
    failures.current = 0;
    epoch.current += 1;
    status.current = next;
    stopRef.current = stop;
    setState(emptyState(epoch.current, next, message, stop));
  }
  function publish(
    current: Chain,
    next: LibraryGraphStatus,
    message = '',
    settle = false,
    stop: LibraryGraphStop | null = null
  ) {
    status.current = next;
    stopRef.current = stop;
    const snapshot = { nodes: [...current.nodes.values()], edges: [...current.edges.values()] };
    setState(previous => ({
      ...snapshot,
      status: next,
      message,
      stop,
      opaque: [...current.opaque.values()],
      pending: current.pending.size,
      coverage: current.coverage,
      settled: settle ? snapshot : previous.settled,
      // The preview is its own lifetime: enrichment never deletes the first paint.
      preview: previous.preview,
      previewStatus: previous.previewStatus,
      epoch: epoch.current,
    }));
  }
  const nextBudget = () => GRAPH_BUDGETS_MS[Math.min(failures.current, ATTEMPTS - 1)];
  /** The folded first view's own stop: everything is drawn, the rest waits for a click. */
  const foldedStop = (): LibraryGraphStop => ({
    cause: 'request_limit',
    recovery: 'continue',
    answered: true,
    attempt: 0,
    attempts: ATTEMPTS,
    nextBudgetMs: nextBudget(),
  });

  /**
   * The bounded aggregate read. It runs beside the walk and publishes whatever it gets:
   * the canvas paints from one response, and the walk is never gated on it. A deadline
   * or a transport failure here is silent on purpose -- it consumes no walk attempt and
   * the reader sees the walk's own honest state instead of two failures.
   */
  async function readPreview(): Promise<GraphPreview | null> {
    if (!scope) return null;
    const own = new AbortController();
    previewController.current = own;
    const id = generation.current;
    setState(previous => ({ ...previous, previewStatus: 'loading' }));
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      own.abort();
    }, GRAPH_BUDGETS_MS[0]);
    try {
      const preview = await fetchWikiGraphPreview({ signal: own.signal });
      if (generation.current !== id || own.signal.aborted) return null;
      setState(previous => ({
        ...previous,
        preview,
        previewStatus: 'ready',
      }));
      // A folded payload that lands after the fallback window closed is still the first
      // view: the walk started without its answer, and its next cursor describes a setup
      // the reader is not looking at (a 409 on staging), so any stop it published would
      // replace the folded graph. Abort it; the batch's own abort path publishes nothing.
      // The published state keeps the preview queued just above, so the paint survives.
      if (preview.groups?.length && autoStarted.current && controller.current) {
        autoStarted.current = false;
        controller.current.abort();
        controller.current = null;
        chain.current = freshChain();
        publish(chain.current, 'limited', LIBRARY_GRAPH_MESSAGES.folded, true, foldedStop());
      }
      return preview;
    } catch {
      if (generation.current !== id) return null;
      // A cancel already reset the whole graph; a deadline or a transport failure only
      // retires the preview, and the walk still runs.
      if (own.signal.aborted && !timedOut) return null;
      setState(previous => ({ ...previous, previewStatus: 'unavailable' }));
      return null;
    } finally {
      clearTimeout(timer);
      if (previewController.current === own) previewController.current = null;
    }
  }

  /**
   * The bounded preview paints first; the cursor walk enriches beside it.
   *
   * A folded preview is the first view, not a sample of one: its groups stand for
   * populations the walk cannot redraw, so publishing `limited` and a `continue` recovery
   * is the whole answer and the walk waits for the reader's explicit "Load more pages".
   * That recovery needs a chain to continue from, so the chain is created here -- without
   * it the action would be visible and dead. Without groups the walk starts as today.
   */
  async function open() {
    if (!scope || opened.current) return;
    opened.current = true;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const preview = await Promise.race([
      readPreview(),
      new Promise<null>(resolve => {
        timer = setTimeout(() => resolve(null), GRAPH_PREVIEW_WAIT_MS);
      }),
    ]);
    if (timer) clearTimeout(timer);
    if (preview?.groups?.length) {
      chain.current = freshChain();
      publish(chain.current, 'limited', LIBRARY_GRAPH_MESSAGES.folded, true, foldedStop());
      return;
    }
    // This walk runs without the preview's answer. If the folded payload arrives after the
    // window closes, `readPreview` adopts the first view instead of letting this walk go on.
    autoStarted.current = true;
    start();
  }

  useEffect(() => {
    reset();
    return stopRequests;
    // Only a scope change disposes the collection; the helpers read refs.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope]);

  async function batch(current: Chain) {
    if (!scope || controller.current) return;
    const own = new AbortController();
    controller.current = own;
    const id = generation.current;
    const identity = scope;
    const budget = nextBudget();
    const windowsBefore = current.windows;
    const still = () => generation.current === id && scopeRef.current === identity;
    let timedOut = false;
    let cursor: string | null = current.cursor;
    const timer = setTimeout(() => {
      timedOut = true;
      own.abort();
    }, budget);
    /** A deadline or transport stop: progress in this batch is not a failure, no progress is. */
    function interrupted(cause: 'deadline' | 'transport') {
      if (current.windows > windowsBefore) {
        failures.current = 0;
        publish(
          current,
          'limited',
          cause === 'deadline'
            ? LIBRARY_GRAPH_MESSAGES.progressDeadline(budget)
            : LIBRARY_GRAPH_MESSAGES.progressTransport,
          true,
          {
            cause,
            recovery: 'continue',
            answered: true,
            attempt: 0,
            attempts: ATTEMPTS,
            nextBudgetMs: nextBudget(),
          }
        );
        return;
      }
      failures.current += 1;
      const answered = current.windows > 0;
      const exhausted = failures.current >= ATTEMPTS;
      publish(
        current,
        'error',
        exhausted
          ? LIBRARY_GRAPH_MESSAGES.exhausted(answered)
          : cause === 'deadline'
            ? LIBRARY_GRAPH_MESSAGES.noAnswer(budget, answered)
            : LIBRARY_GRAPH_MESSAGES.noTransport(answered),
        true,
        {
          cause,
          recovery: exhausted ? 'reload' : 'retry',
          answered,
          attempt: failures.current,
          attempts: ATTEMPTS,
          nextBudgetMs: exhausted ? null : nextBudget(),
        }
      );
    }
    publish(current, 'loading');
    try {
      for (let request = 0; request < GRAPH_AUTO_REQUESTS; request += 1) {
        cursor = current.cursor;
        const page = await fetchWikiLibraryGraph({
          signal: own.signal,
          cursor: cursor ?? undefined,
        });
        if (!still()) return;
        if (own.signal.aborted) {
          // The deadline passed while this window was in flight: it was never validated.
          if (timedOut) interrupted('deadline');
          return;
        }
        accept(current, page, cursor);
        if (current.complete) {
          failures.current = 0;
          publish(current, 'complete', '', true);
          return;
        }
        publish(current, 'loading');
      }
      failures.current = 0;
      publish(current, 'limited', LIBRARY_GRAPH_MESSAGES.limited, true, {
        cause: 'request_limit',
        recovery: 'continue',
        answered: true,
        attempt: 0,
        attempts: ATTEMPTS,
        nextBudgetMs: nextBudget(),
      });
    } catch (error) {
      if (!still()) return;
      // A user cancel already published its own state.
      if (own.signal.aborted && !timedOut) return;
      // Authority and protocol loss win over progress and retry accounting.
      if (
        isAuthorityLoss(error) ||
        (error instanceof ApiClientError && error.status === 404 && !cursor)
      ) {
        reset();
        lossRef.current();
      } else if (error instanceof ApiClientError && error.status === 404)
        reset('stale', LIBRARY_GRAPH_MESSAGES.expired, lost('authority_changed'));
      else if (
        error instanceof CatalogProtocolError ||
        (error instanceof ApiClientError && error.status === 409)
      )
        reset('stale', LIBRARY_GRAPH_MESSAGES.changed, lost('authority_changed'));
      else if (error instanceof ApiClientError && error.status === 400)
        reset('error', LIBRARY_GRAPH_MESSAGES.rejected, lost('rejected'));
      else interrupted(timedOut ? 'deadline' : 'transport');
    } finally {
      clearTimeout(timer);
      if (controller.current === own) controller.current = null;
    }
  }
  function start() {
    const next = freshChain();
    chain.current = next;
    void batch(next);
  }
  return {
    state,
    /** Open the graph: the bounded preview and the enrichment walk start together. */
    ensure() {
      if (scope && !chain.current && !opened.current && status.current === 'idle') void open();
    },
    /** One explicit batch from the last good cursor, after progress, a limit or a cancel. */
    loadMore() {
      if (chain.current && stopRef.current?.recovery === 'continue' && !controller.current) {
        autoStarted.current = false;
        void batch(chain.current);
      }
    },
    /** The one explicit retry of a batch that validated nothing, with the longer deadline. */
    retry() {
      if (chain.current && stopRef.current?.recovery === 'retry' && !controller.current) {
        autoStarted.current = false;
        void batch(chain.current);
      }
    },
    cancel() {
      // A cancel during the preview abandons the visit; enrichment has not started.
      if (previewController.current && !controller.current) {
        reset();
        return;
      }
      if (!controller.current || !chain.current) return;
      const current = chain.current;
      stopRequests();
      publish(current, 'cancelled', LIBRARY_GRAPH_MESSAGES.cancelled, true, {
        cause: 'cancelled',
        recovery: 'continue',
        answered: current.windows > 0,
        attempt: failures.current,
        attempts: ATTEMPTS,
        nextBudgetMs: nextBudget(),
      });
    },
    clear: () => reset(),
    /** Graph-only disposal; the open page and its reader are untouched. */
    invalidate: (message: string = LIBRARY_GRAPH_MESSAGES.changed) =>
      reset('stale', message, lost('authority_changed')),
    /** Explicit fresh chain with no cursor, after a stale or rejected read or exhaustion. */
    reload() {
      reset();
      void open();
    },
  };
}
export type LibraryGraphController = ReturnType<typeof useCompanyBrainLibraryGraph>;
