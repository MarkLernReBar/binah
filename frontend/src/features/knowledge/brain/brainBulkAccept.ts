/**
 * "Accept all": one person's click, every outstanding proposal decided one at a time.
 *
 * The Brain's acceptance invariant is that acceptance is a person's act, audited
 * per proposal. This module therefore does not batch anything on the wire: it
 * walks the waiting pages, the facts waiting on accepted pages and the edits to
 * accepted pages, and for each one makes the SAME two calls the single review
 * card makes for that kind — a complete preview and then the decision carrying
 * that preview's token and base version. Every item therefore still gets its own
 * `BrainReviewDecision`, its own revision and the admin's own name.
 *
 * Why a client loop rather than a new endpoint: the decision endpoint is the
 * audited path and this slice forbids a backend change. The cost is two requests
 * per item plus queue reads per window; the measured runtime and the case for a
 * server-side `accept-batch` are in the slice's PR.
 *
 * The loop is framework-free and its three calls are injected, so the rules
 * below are testable without React: at most `BULK_ACCEPT_CONCURRENCY` items in
 * flight, one retry per item for a network, timeout or 5xx answer, a conflict
 * counts as already handled, three consecutive failures stop the run, and an
 * item is only ever accepted from a preview that parsed.
 */
import { ApiClientError } from '@/data/apiClient';
import { brainTypeGroup } from './brainPageTypes';
import { plainClaimText } from './plainBrainText';
import type {
  BrainAcceptResult,
  BrainProposalPreview,
  BrainProposalSelection,
  BrainQueue,
  BrainQueueClaimProposal,
  BrainQueueEdit,
  BrainQueueGroup,
  BrainQueueQuery,
} from './brainContracts';

/** The seven filing groups, in the order the server lists them, with their on-screen names. */
export const QUEUE_GROUPS: ReadonlyArray<{ key: BrainQueueGroup; label: string }> = [
  { key: 'company', label: 'Company' },
  { key: 'market', label: 'Market' },
  { key: 'story', label: 'Story' },
  { key: 'motion', label: 'Motion' },
  { key: 'memory', label: 'Memory' },
  { key: 'support', label: 'Support' },
  { key: 'other', label: 'Other' },
];

/** How many items one run may have in flight, whole-run and not per window. */
export const BULK_ACCEPT_CONCURRENCY = 3;

/** Consecutive failed items that end the run; one failure is not evidence of a broken server. */
export const BULK_ACCEPT_FAILURES_TO_STOP = 3;

/**
 * How long one item's preview or decision may take before the run gives up on
 * that try: 20 s, which is the Knowledge reader's first CONTINUATION bound
 * (`readBudgetMs(1)` = `FIRST_READ_MS * 2` in
 * `frontend/src/features/knowledge/wiki/companyBrainReaderState.ts`), i.e. the
 * slowest a Knowledge surface already tolerates before it calls a read stalled.
 * It is not a new target. Without a deadline a stalled socket would leave the
 * dialog "running" for ever with nothing to press. A timed-out decision is never
 * assumed unwritten — the retry re-previews first, so a write that landed
 * answers 409.
 */
export const BULK_ACCEPT_DEADLINE_MS = 20_000;

/** A request that outlived its deadline. Distinct from a network error in the receipt. */
class BulkAcceptTimeout extends Error {
  constructor() {
    super('Bulk accept request deadline passed');
    this.name = 'BulkAcceptTimeout';
  }
}

/**
 * Resolve with `work`, or reject with `BulkAcceptTimeout` once `deadlineMs`
 * passes. The timer is always cleared, so a settled run leaves nothing behind.
 * The underlying request keeps its own lifecycle; this only stops the run
 * waiting for it.
 */
export async function withDeadline<T>(
  work: Promise<T>,
  deadlineMs = BULK_ACCEPT_DEADLINE_MS
): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | null = null;
  try {
    return await Promise.race([
      work,
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => reject(new BulkAcceptTimeout()), deadlineMs);
      }),
    ]);
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
}

/**
 * The group a queue row files under. The server derives the group from the
 * page's type and sends no group field, so the client uses the same authority
 * (`brainTypeGroup`, guarded against backend drift) and files an untyped or
 * unknown type where the server files it: `other`.
 */
export function queueGroupOf(pageType: string | null | undefined): BrainQueueGroup {
  return brainTypeGroup(pageType) ?? 'other';
}

/** The pages waiting in one group, from the queue's unfiltered facet counts. */
export function groupCount(
  facets: Record<BrainQueueGroup, number>,
  group: BrainQueueGroup
): number {
  const count = facets[group];
  return Number.isFinite(count) && count > 0 ? count : 0;
}

/** Every page waiting in any group. */
export function waitingPageCount(facets: Record<BrainQueueGroup, number>): number {
  return QUEUE_GROUPS.reduce((total, entry) => total + groupCount(facets, entry.key), 0);
}

/**
 * The proposals that are NOT pages: facts waiting on an already accepted page
 * and edits to an accepted page, which "Accept all" now settles in the same run.
 * `sum(facets) + claims + edits === total` is the queue contract, so this
 * subtraction is exact even though both lists are capped at 200 rows: `total`
 * and `facets` are both computed before the cap and before any filter. The
 * SPLIT between facts and edits is not recoverable above the caps, which is why
 * the dialog counts them as one row.
 */
export function factsAndEditsCount(total: number, facets: Record<BrainQueueGroup, number>): number {
  return Math.max(0, total - waitingPageCount(facets));
}

/** What has been accepted, by kind: the receipt counts them separately. */
export type BulkAcceptCounts = { pages: number; facts: number; edits: number };

export function acceptedTotal(counts: BulkAcceptCounts): number {
  return counts.pages + counts.facts + counts.edits;
}

/** The kind of proposal one decision settles. */
export type BulkAcceptKind = BrainProposalSelection['kind'];

/** The plain noun a receipt and a failure reason use for one kind. */
function itemNoun(kind: BulkAcceptKind): string {
  if (kind === 'claim') return 'fact';
  return kind;
}

/**
 * The one identity a run uses for "this item": it survives a retry and is
 * disjoint across kinds, so a claim and a page that share a UUID cannot collide.
 */
export function selectionKey(selection: BrainProposalSelection): string {
  if (selection.kind === 'claim') return `claim:${selection.claim_id}`;
  if (selection.kind === 'edit') return `edit:${selection.edit_id}`;
  return `page:${selection.page_id}`;
}

export type BulkAcceptFailure = {
  /** Exactly the selection that failed, so a retry re-runs this item and nothing else. */
  selection: BrainProposalSelection;
  title: string;
  /** Plain words, shown beside the title; never a status code. */
  reason: string;
};

export type BulkAcceptStopReason =
  | 'access'
  | 'rate_limited'
  | 'consecutive_failures'
  | 'queue_unavailable'
  | 'stopped';

export type BulkAcceptStop = { reason: BulkAcceptStopReason; message: string };

/** What the run has done so far. `total` is what it intends to settle. */
export type BulkAcceptProgress = {
  accepted: BulkAcceptCounts;
  already: number;
  failed: readonly BulkAcceptFailure[];
  settled: number;
  total: number;
  stop: BulkAcceptStop | null;
  pauseSeconds?: number;
};

export type BulkAcceptResult = BulkAcceptProgress;

export type BulkAcceptDeps = {
  fetchQueue: (query: BrainQueueQuery) => Promise<BrainQueue>;
  fetchPreview: (selection: BrainProposalSelection) => Promise<BrainProposalPreview>;
  accept: (
    selection: BrainProposalSelection,
    preview: BrainProposalPreview
  ) => Promise<BrainAcceptResult>;
  /** Per-request deadline; tests shorten it. Defaults to `BULK_ACCEPT_DEADLINE_MS`. */
  deadlineMs?: number;
};

export type BulkAcceptPlan = {
  /** The page groups whose pages this run may accept. */
  groups: ReadonlySet<BrainQueueGroup>;
  /** Whether facts waiting on accepted pages are in scope. */
  facts: boolean;
  /** Whether edits to accepted pages are in scope. */
  edits: boolean;
  /** The current view's filters: the same read the queue itself makes. */
  query: BrainQueueQuery;
  /** Items the run intends to settle, from the checked rows. */
  total: number;
  /**
   * A retry run: only these selections may be attempted, and each one that the
   * read window does not contain is reported as still waiting rather than dropped.
   */
  retry?: readonly BulkAcceptFailure[];
};

export type BulkAcceptRun = {
  promise: Promise<BulkAcceptResult>;
  /** Finish the items already in flight, then stop. Never cancels an in-flight decision. */
  stop: () => void;
};

const STOP_MESSAGES: Record<BulkAcceptStopReason, string> = {
  access: 'You no longer have access to accept proposals. The run stopped.',
  rate_limited: 'The server asked us to slow down. The run stopped.',
  consecutive_failures: `${
    BULK_ACCEPT_FAILURES_TO_STOP === 3 ? 'Three' : BULK_ACCEPT_FAILURES_TO_STOP
  } items in a row could not be accepted. The run stopped.`,
  queue_unavailable: 'The list of waiting items could not be read. The run stopped.',
  stopped: 'You stopped the run. What was already accepted stays accepted.',
};

function stopFor(reason: BulkAcceptStopReason): BulkAcceptStop {
  return { reason, message: STOP_MESSAGES[reason] };
}

/**
 * The per-item reasons a person reads beside a failed title. Each names the
 * kind, because the run now carries three and "this page" would be wrong for a
 * fact or an edit.
 */
const REASONS = {
  failed: (noun: string) => `This ${noun} could not be accepted. Try again.`,
  slow: (noun: string) => `This ${noun} took too long to answer, so it was not accepted.`,
  refused: (noun: string) => `This ${noun} was refused, so it was not accepted.`,
  unreadable: (noun: string) =>
    `The answer about this ${noun} could not be read, so it was not accepted.`,
  unexpected: (noun: string) =>
    `This ${noun} did not match what was reviewed, so it was not accepted.`,
  unreached: (noun: string) =>
    `This ${noun} is still waiting: it was not in the list of items this run read.`,
  notTried: (noun: string) => `This ${noun} was not tried because the run stopped first.`,
};

type Answer =
  | { kind: 'accepted' }
  | { kind: 'already' }
  | { kind: 'retryable'; reason: string }
  | { kind: 'permanent'; reason: string }
  | { kind: 'stop'; reason: 'access' | 'rate_limited' | 'stopped' };

/**
 * One outcome for one call, in the four terms the run needs.
 *
 * A conflict or a vanished proposal is "already handled", not a failure: the
 * item is no longer waiting, which is the outcome the person asked for. The
 * kind is only there so the plain reason names the right noun.
 */
export function classifyBulkAnswer(error: unknown, kind: BulkAcceptKind = 'page'): Answer {
  const noun = itemNoun(kind);
  if (error instanceof BulkAcceptTimeout) return { kind: 'retryable', reason: REASONS.slow(noun) };
  if (error instanceof ApiClientError) {
    const { status } = error;
    if (status === 401 || status === 403) return { kind: 'stop', reason: 'access' };
    if (status === 429) return { kind: 'stop', reason: 'rate_limited' };
    if (status === 404 || status === 409) return { kind: 'already' };
    if (status >= 500) return { kind: 'retryable', reason: REASONS.failed(noun) };
    // A 4xx the server chose to refuse: retrying it would repeat the refusal.
    if (status >= 400) return { kind: 'permanent', reason: REASONS.refused(noun) };
    // A 2xx whose body would not parse is a broken upstream answer, not a decision.
    return { kind: 'permanent', reason: REASONS.unreadable(noun) };
  }
  // A fetch that never produced a response is transient: the next try may work.
  if (error instanceof TypeError) return { kind: 'retryable', reason: REASONS.failed(noun) };
  // Anything else came from the adapter's contract checks: never accept from it.
  return { kind: 'permanent', reason: REASONS.unexpected(noun) };
}

function pageSelection(pageId: string): BrainProposalSelection {
  return { kind: 'page', page_id: pageId, with_claims: true };
}

/** The claim review the single card makes: the fact is settled against its accepted page. */
function claimSelection(claim: BrainQueueClaimProposal): BrainProposalSelection {
  return { kind: 'claim', page_slug: claim.page_slug, claim_id: claim.claim_id };
}

/** The edit review the single card makes: the change is settled against its accepted page. */
function editSelection(edit: BrainQueueEdit): BrainProposalSelection {
  return { kind: 'edit', page_id: edit.page_id, edit_id: edit.edit_id };
}

/**
 * Walk the checked page groups, then the facts and edits in the current view,
 * and accept every item in scope.
 *
 * `onProgress` is called after every resolved item and at the end, with a fresh
 * immutable snapshot, so the caller never reads mutable run state.
 */
export function startBulkAccept(
  plan: BulkAcceptPlan,
  deps: BulkAcceptDeps,
  onProgress: (progress: BulkAcceptProgress) => void
): BulkAcceptRun {
  const deadlineMs = deps.deadlineMs ?? BULK_ACCEPT_DEADLINE_MS;
  const accepted: BulkAcceptCounts = { pages: 0, facts: 0, edits: 0 };
  let already = 0;
  const failed: BulkAcceptFailure[] = [];
  let stop: BulkAcceptStop | null = null;
  let stopRequested = false;
  let pauseInterrupted = false;
  let pauseSeconds: number | undefined;
  let pauseUntil = 0;
  let pausePromise: Promise<void> | null = null;
  let releasePause: (() => void) | null = null;
  let pauseTimer: ReturnType<typeof setTimeout> | null = null;
  let consecutiveFailures = 0;
  // Selections this run has resolved, or given up on: a refetch must not see them again.
  const attempted = new Set<string>();
  const retryKeys = new Set((plan.retry ?? []).map(entry => selectionKey(entry.selection)));
  const inFlight = new Set<Promise<void>>();

  const settled = () => acceptedTotal(accepted) + already + failed.length;

  /** A retry run may only touch the selections it was asked about. */
  function inScope(selection: BrainProposalSelection): boolean {
    if (attempted.has(selectionKey(selection))) return false;
    return !plan.retry || retryKeys.has(selectionKey(selection));
  }

  function countAccepted(kind: BulkAcceptKind) {
    if (kind === 'page') accepted.pages += 1;
    else if (kind === 'claim') accepted.facts += 1;
    else accepted.edits += 1;
  }

  function snapshot(): BulkAcceptProgress {
    const done = settled();
    return {
      accepted: { ...accepted },
      already,
      failed: [...failed],
      settled: done,
      // A search can reveal fewer items than the counts promised, and a later
      // window can reveal more; the bar follows what the run has actually seen.
      total: Math.max(plan.total, done),
      stop,
      ...(pauseSeconds === undefined ? {} : { pauseSeconds }),
    };
  }

  function emit() {
    onProgress(snapshot());
  }

  function finishStop(reason: BulkAcceptStopReason) {
    if (!stop) stop = stopFor(reason);
  }

  function endPause() {
    if (pauseTimer !== null) clearTimeout(pauseTimer);
    pauseTimer = null;
    pauseUntil = 0;
    pauseSeconds = undefined;
    const release = releasePause;
    releasePause = null;
    pausePromise = null;
    emit();
    release?.();
  }

  function pauseFor(seconds: number) {
    const until = Date.now() + seconds * 1000;
    if (!pausePromise) {
      pausePromise = new Promise<void>(resolve => {
        releasePause = resolve;
      });
    }
    if (until >= pauseUntil) {
      pauseUntil = until;
      pauseSeconds = seconds;
      if (pauseTimer !== null) clearTimeout(pauseTimer);
      pauseTimer = setTimeout(endPause, Math.max(0, until - Date.now()));
      emit();
    }
  }

  class PauseStopped extends Error {}

  async function request<T>(start: () => Promise<T>): Promise<T> {
    for (;;) {
      if (pauseInterrupted) throw new PauseStopped();
      while (pausePromise) {
        await pausePromise;
        if (stopRequested) throw new PauseStopped();
      }
      try {
        return await withDeadline(start(), deadlineMs);
      } catch (error) {
        if (
          error instanceof ApiClientError &&
          error.status === 429 &&
          typeof error.retryAfterSeconds === 'number'
        ) {
          if (stopRequested) throw new PauseStopped();
          pauseFor(error.retryAfterSeconds);
          continue;
        }
        throw error;
      }
    }
  }

  async function attempt(selection: BrainProposalSelection): Promise<Answer> {
    let preview: BrainProposalPreview;
    try {
      preview = await request(() => deps.fetchPreview(selection));
    } catch (error) {
      if (error instanceof PauseStopped) return { kind: 'stop', reason: 'stopped' };
      return classifyBulkAnswer(error, selection.kind);
    }
    try {
      await request(() => deps.accept(selection, preview));
      return { kind: 'accepted' };
    } catch (error) {
      if (error instanceof PauseStopped) return { kind: 'stop', reason: 'stopped' };
      return classifyBulkAnswer(error, selection.kind);
    }
  }

  function recordFailure(selection: BrainProposalSelection, title: string, reason: string) {
    failed.push({ selection, title, reason });
    consecutiveFailures += 1;
    if (consecutiveFailures >= BULK_ACCEPT_FAILURES_TO_STOP) finishStop('consecutive_failures');
    emit();
  }

  async function resolveItem(selection: BrainProposalSelection, title: string): Promise<void> {
    attempted.add(selectionKey(selection));
    const first = await attempt(selection);
    if (first.kind === 'accepted') {
      countAccepted(selection.kind);
      consecutiveFailures = 0;
      emit();
      return;
    }
    if (first.kind === 'already') {
      already += 1;
      consecutiveFailures = 0;
      emit();
      return;
    }
    if (first.kind === 'stop') {
      finishStop(first.reason);
      emit();
      return;
    }
    if (first.kind === 'permanent') {
      recordFailure(selection, title, first.reason);
      return;
    }
    // Retryable: one more try. This runs even after another item has stopped the
    // run — a stop ends the wait for a free slot, never a retry already under
    // way — while a stop answer here ends the run. The retry re-previews first,
    // so a lost decision whose write landed answers 409 and is counted as
    // already handled, never as a second acceptance.
    const second = await attempt(selection);
    if (second.kind === 'accepted') {
      countAccepted(selection.kind);
      consecutiveFailures = 0;
      emit();
      return;
    }
    if (second.kind === 'already') {
      already += 1;
      consecutiveFailures = 0;
      emit();
      return;
    }
    if (second.kind === 'stop') {
      finishStop(second.reason);
      emit();
      return;
    }
    recordFailure(selection, title, second.reason);
  }

  /** Dispatch the given work under the whole-run in-flight limit, then let it all finish. */
  async function dispatch(work: ReadonlyArray<() => Promise<void>>): Promise<void> {
    for (const start of work) {
      if (stop || stopRequested) break;
      if (inFlight.size >= BULK_ACCEPT_CONCURRENCY) await Promise.race(inFlight);
      if (stop || stopRequested) break;
      const task = start();
      inFlight.add(task);
      void task.finally(() => {
        inFlight.delete(task);
      });
    }
    // Stop dispatching here, but let every item already in flight finish.
    await Promise.all([...inFlight]);
  }

  /** One queue read. Without it there is nothing to accept, so a failure always ends the run. */
  async function readQueue(query: BrainQueueQuery): Promise<BrainQueue | null> {
    try {
      return await request(() => deps.fetchQueue(query));
    } catch (error) {
      if (error instanceof PauseStopped) {
        finishStop('stopped');
        return null;
      }
      const answer = classifyBulkAnswer(error);
      // With the access/rate-limit reason when that is what the server said, and
      // "the list could not be read" otherwise.
      finishStop(answer.kind === 'stop' ? answer.reason : 'queue_unavailable');
      return null;
    }
  }

  async function pagesPhase(): Promise<void> {
    // One read PER CHECKED GROUP, in the catalog's own order. This is not
    // decoration: an unfiltered queue read is capped at 200 rows after the
    // group-rank ordering, so a checked group that ranks behind an unchecked
    // group with more than 200 waiting pages would never appear in the window
    // and its pages would be silently skipped. `group` is applied before the
    // cap by contract, so the group's own pages are always reachable, and the
    // repeat reads are how a group larger than 200 still drains.
    const orderedGroups = QUEUE_GROUPS.map(entry => entry.key).filter(key => plan.groups.has(key));
    for (const group of orderedGroups) {
      while (!stop && !stopRequested) {
        const queue = await readQueue({ ...plan.query, group });
        if (!queue || stop) break;
        // The row's own type must still file under the group that was read: the
        // server is the authority for the filter, and this guard is what keeps
        // a page from a group the person did NOT check out of the run, even if
        // an older or misbehaving server ignored the query.
        const rows = queue.pages.filter(
          row => queueGroupOf(row.page_type) === group && inScope(pageSelection(row.page_id))
        );
        if (rows.length === 0) break;
        await dispatch(rows.map(row => () => resolveItem(pageSelection(row.page_id), row.title)));
      }
      if (stop || stopRequested) break;
    }
  }

  async function factsAndEditsPhase(): Promise<void> {
    // ONE read per window with the VIEW's own query. The queue narrows claims
    // and edits by the page they belong to, so the active chip and the search
    // narrow them exactly as they narrow the list on screen; the row-level
    // group guard the page phase has is not derivable here because a claim row
    // carries no page type, and the server is the authority for its filter.
    while (!stop && !stopRequested) {
      const queue = await readQueue(plan.query);
      if (!queue || stop) break;
      const claims: BrainQueueClaimProposal[] = plan.facts
        ? queue.claims.filter(row => inScope(claimSelection(row)))
        : [];
      const edits: BrainQueueEdit[] = plan.edits
        ? queue.edits.filter(row => inScope(editSelection(row)))
        : [];
      const work: Array<() => Promise<void>> = [
        ...claims.map(row => () => resolveItem(claimSelection(row), plainClaimText(row.text))),
        ...edits.map(row => () => resolveItem(editSelection(row), row.title)),
      ];
      if (work.length === 0) break;
      await dispatch(work);
    }
  }

  async function run(): Promise<BulkAcceptResult> {
    if (plan.groups.size === 0 && !plan.facts && !plan.edits) {
      emit();
      return snapshot();
    }
    await pagesPhase();
    if (!stop && !stopRequested && (plan.facts || plan.edits)) await factsAndEditsPhase();
    if (stopRequested && !stop) finishStop('stopped');
    // A retry run was asked about specific items. One that was never attempted
    // is still waiting and the receipt must say so rather than drop it — with
    // the true cause: the run stopped before it, or the read window no longer
    // contained it.
    const stoppedBeforeDispatch = stop !== null;
    for (const entry of plan.retry ?? []) {
      if (!attempted.has(selectionKey(entry.selection))) {
        failed.push({
          ...entry,
          reason: stoppedBeforeDispatch
            ? REASONS.notTried(itemNoun(entry.selection.kind))
            : REASONS.unreached(itemNoun(entry.selection.kind)),
        });
      }
    }
    emit();
    return snapshot();
  }

  return {
    promise: run(),
    stop: () => {
      stopRequested = true;
      if (pausePromise) {
        pauseInterrupted = true;
        endPause();
      }
    },
  };
}

/** `3 pages`, `1 fact`, `2 edits`: the receipt's own list of what was accepted. */
function acceptedPhrase(counts: BulkAcceptCounts): string {
  const parts: string[] = [];
  if (counts.pages > 0) parts.push(`${counts.pages} ${counts.pages === 1 ? 'page' : 'pages'}`);
  if (counts.facts > 0) parts.push(`${counts.facts} ${counts.facts === 1 ? 'fact' : 'facts'}`);
  if (counts.edits > 0) parts.push(`${counts.edits} ${counts.edits === 1 ? 'edit' : 'edits'}`);
  return parts.length ? parts.join(', ') : 'nothing';
}

/** The done sentence, in words a person can check against the queue, counted by kind. */
export function bulkAcceptDoneSentence(result: BulkAcceptProgress): string {
  const alreadyVerb = result.already === 1 ? 'was' : 'were';
  return `Accepted ${acceptedPhrase(result.accepted)}. ${result.already} ${alreadyVerb} already handled. ${result.failed.length} failed.`;
}
