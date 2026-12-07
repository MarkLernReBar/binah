import { describe, expect, it, vi } from 'vitest';
import { ApiClientError } from '@/data/apiClient';
import type {
  BrainAcceptResult,
  BrainProposalPreview,
  BrainProposalSelection,
  BrainQueueClaimProposal,
  BrainQueueEdit,
  BrainQueueGroup,
  BrainQueuePage,
} from './brainContracts';
import {
  BULK_ACCEPT_CONCURRENCY,
  BULK_ACCEPT_DEADLINE_MS,
  acceptedTotal,
  bulkAcceptDoneSentence,
  factsAndEditsCount,
  groupCount,
  classifyBulkAnswer,
  queueGroupOf,
  selectionKey,
  startBulkAccept,
  waitingPageCount,
  withDeadline,
  type BulkAcceptDeps,
  type BulkAcceptPlan,
  type BulkAcceptProgress,
} from './brainBulkAccept';

const FACETS: Record<BrainQueueGroup, number> = {
  company: 0,
  market: 0,
  story: 0,
  motion: 0,
  memory: 0,
  support: 0,
  other: 0,
};

/**
 * The brief's number, written as a literal so a change to the constant cannot
 * rename the test that is supposed to catch it.
 */
const IN_FLIGHT_LIMIT = 3;

/**
 * A page in the Company group: `company-description` is one of the 27 catalogued
 * types. A legacy type such as `concept` files to Other, which the mapping test
 * pins separately.
 */
function page(index: number, pageType = 'company-description'): BrainQueuePage {
  return {
    page_id: `page-${String(index).padStart(3, '0')}`,
    slug: `page-${index}`,
    title: `Waiting page ${index}`,
    page_type: pageType,
    author_kind: 'agent',
    author_ref: 'aria:writer',
    claims: [],
  };
}

/** A fact waiting on an already accepted page: the queue's `claims` list. */
function claim(index: number): BrainQueueClaimProposal {
  return {
    claim_id: `claim-${String(index).padStart(3, '0')}`,
    page_slug: `accepted-page-${index}`,
    text: `A new fact ${index}`,
    source_ref: 'native:reference',
  };
}

/** A proposed change to an already accepted page: the queue's `edits` list. */
function edit(index: number): BrainQueueEdit {
  return {
    edit_id: `edit-${String(index).padStart(3, '0')}`,
    page_id: `accepted-page-${index}`,
    page_slug: `accepted-page-${index}`,
    title: `Accepted page ${index}`,
    reason: 'A better sentence',
    proposed_by: 'user:2',
    base_version: 3,
  };
}

function previewFor(key: string): BrainProposalPreview {
  // The run never inspects the preview: it hands back exactly what the preview
  // call returned. The token is the identity the accept assertion reads.
  return {
    preview_token: `bp1:${key}`,
    target: { kind: 'page', page_id: key },
  } as unknown as BrainProposalPreview;
}

function accepted(): BrainAcceptResult {
  return {
    decision: 'accept',
    page_id: 'accepted-page',
    revision_version: 1,
    accepted_claims: [],
  };
}

function httpError(status: number): ApiClientError {
  return new ApiClientError('failed', status, null);
}

function rateLimited(seconds: number): ApiClientError {
  return new ApiClientError('failed', 429, null, null, seconds);
}

function plan(overrides: Partial<BulkAcceptPlan> = {}): BulkAcceptPlan {
  return {
    groups: new Set<BrainQueueGroup>(['company']),
    facts: false,
    edits: false,
    query: { q: '', group: 'company' },
    total: 210,
    ...overrides,
  };
}

/** A plan that settles the two non-page kinds in an unnarrowed view. */
function everything(overrides: Partial<BulkAcceptPlan> = {}): BulkAcceptPlan {
  return plan({
    groups: new Set<BrainQueueGroup>(),
    facts: true,
    edits: true,
    query: { q: '', group: '' },
    total: 2,
    ...overrides,
  });
}

function failedKeys(result: { failed: ReadonlyArray<{ selection: BrainProposalSelection }> }) {
  return result.failed.map(failure => selectionKey(failure.selection));
}

/** Let the run's queued microtasks and zero-delay timers do their work. */
async function until(predicate: () => boolean, ticks = 200): Promise<void> {
  for (let index = 0; index < ticks; index += 1) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 0));
  }
  if (!predicate()) throw new Error('condition was never reached');
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promised = new Promise<T>(innerResolve => {
    resolve = innerResolve;
  });
  return { promise: promised, resolve };
}

/**
 * A stand-in for the server that behaves like it: the queue read honours the
 * `group` filter and a 200-row cap, and an accepted proposal leaves the pending
 * set of its own kind. Tests that need an item to vanish for another reason (a
 * conflict, a proposal decided elsewhere) mutate `state` in their own hook.
 */
function bulkServer(
  pending: BrainQueuePage[],
  options: {
    preview?: (key: string, callForKey: number) => Promise<BrainProposalPreview>;
    accept?: (key: string, preview: BrainProposalPreview, callForKey: number) => BrainAcceptResult;
    cap?: number;
    deadlineMs?: number;
    claims?: BrainQueueClaimProposal[];
    edits?: BrainQueueEdit[];
  } = {}
) {
  const cap = options.cap ?? 200;
  const state = {
    pages: [...pending],
    claims: [...(options.claims ?? [])],
    edits: [...(options.edits ?? [])],
    reads: [] as string[],
    previews: [] as string[],
    decisions: [] as Array<{ key: string; token: string }>,
  };
  const previewCalls = new Map<string, number>();
  const acceptCalls = new Map<string, number>();

  function facetsNow(): Record<BrainQueueGroup, number> {
    const counts = { ...FACETS };
    for (const row of state.pages) counts[queueGroupOf(row.page_type)] += 1;
    return counts;
  }

  const deps: BulkAcceptDeps = {
    deadlineMs: options.deadlineMs,
    fetchQueue: async query => {
      state.reads.push(query.group ?? '');
      const matched = state.pages.filter(
        row => !query.group || queueGroupOf(row.page_type) === query.group
      );
      const rows = matched.slice(0, cap);
      return {
        pages: rows,
        claims: [...state.claims],
        edits: [...state.edits],
        total: matched.length + state.claims.length + state.edits.length,
        truncated: matched.length > rows.length,
        facets: facetsNow(),
      };
    },
    fetchPreview: selection => {
      const key = selectionKey(selection);
      state.previews.push(key);
      const call = (previewCalls.get(key) ?? 0) + 1;
      previewCalls.set(key, call);
      return options.preview ? options.preview(key, call) : Promise.resolve(previewFor(key));
    },
    accept: async (selection, preview) => {
      const key = selectionKey(selection);
      state.decisions.push({ key, token: preview.preview_token });
      const call = (acceptCalls.get(key) ?? 0) + 1;
      acceptCalls.set(key, call);
      const result = options.accept ? options.accept(key, preview, call) : accepted();
      // An accepted proposal leaves the queue, exactly as the server does it.
      state.pages = state.pages.filter(row => `page:${row.page_id}` !== key);
      state.claims = state.claims.filter(row => `claim:${row.claim_id}` !== key);
      state.edits = state.edits.filter(row => `edit:${row.edit_id}` !== key);
      return result;
    },
  };

  return { deps, state, facetsNow };
}

describe('server-directed pauses', () => {
  it('[acceptance] waits before continuing and accepts every item', async () => {
    vi.useFakeTimers();
    try {
      const server = bulkServer([page(1), page(2), page(3), page(4)], {
        preview: async (key, call) => {
          if (key === 'page:page-001' && call === 1) throw rateLimited(5);
          return previewFor(key);
        },
      });
      const progress: BulkAcceptProgress[] = [];
      const run = startBulkAccept(plan(), server.deps, value => progress.push(value));
      await vi.advanceTimersByTimeAsync(0);
      expect(progress.some(value => value.pauseSeconds === 5)).toBe(true);
      const requests =
        server.state.previews.length + server.state.decisions.length + server.state.reads.length;
      await vi.advanceTimersByTimeAsync(4999);
      expect(
        server.state.previews.length + server.state.decisions.length + server.state.reads.length
      ).toBe(requests);
      await vi.advanceTimersByTimeAsync(1);
      expect((await run.promise).accepted.pages).toBe(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it('[acceptance] retries the refused item and counts it once', async () => {
    vi.useFakeTimers();
    try {
      const server = bulkServer([page(1)], {
        accept: (_key, _preview, call) => {
          if (call === 1) throw rateLimited(2);
          return accepted();
        },
      });
      const run = startBulkAccept(plan(), server.deps, () => undefined);
      await vi.advanceTimersByTimeAsync(2000);
      const result = await run.promise;
      expect(result.accepted.pages).toBe(1);
      expect(result.settled).toBe(1);
      expect(server.state.decisions).toHaveLength(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it('[acceptance] stops during a pause without starting another request', async () => {
    vi.useFakeTimers();
    try {
      const pending = deferred<BrainProposalPreview>();
      const server = bulkServer([page(1), page(2)], {
        preview: async key => {
          if (key === 'page:page-001') throw rateLimited(5);
          return pending.promise;
        },
      });
      const run = startBulkAccept(plan(), server.deps, () => undefined);
      await vi.advanceTimersByTimeAsync(0);
      run.stop();
      pending.resolve(previewFor('page:page-002'));
      await vi.advanceTimersByTimeAsync(0);
      const result = await run.promise;
      expect(result.stop?.reason).toBe('stopped');
      expect(server.state.decisions).toHaveLength(0);
      const requests = server.state.previews.length + server.state.reads.length;
      await vi.advanceTimersByTimeAsync(5000);
      expect(server.state.previews.length + server.state.reads.length).toBe(requests);
    } finally {
      vi.useRealTimers();
    }
  });

  it('[acceptance] waits and retries a rate-limited queue read', async () => {
    vi.useFakeTimers();
    try {
      const server = bulkServer([page(1)]);
      const fetch = server.deps.fetchQueue;
      let calls = 0;
      server.deps.fetchQueue = query => {
        calls += 1;
        return calls === 1 ? Promise.reject(rateLimited(3)) : fetch(query);
      };
      const run = startBulkAccept(plan(), server.deps, () => undefined);
      await vi.advanceTimersByTimeAsync(2999);
      expect(calls).toBe(1);
      await vi.advanceTimersByTimeAsync(1);
      expect((await run.promise).accepted.pages).toBe(1);
      expect(calls).toBeGreaterThan(1);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe('the proposals a bulk accept may touch', () => {
  it('files a page under the group its type belongs to, and an untyped page under Other', () => {
    expect(queueGroupOf('icp')).toBe('market');
    expect(queueGroupOf('decision')).toBe('memory');
    expect(queueGroupOf('company-description')).toBe('company');
    expect(queueGroupOf('index')).toBe('other');
    expect(queueGroupOf('outcome')).toBe('other');
    expect(queueGroupOf('person')).toBe('other');
    expect(queueGroupOf('not-a-known-type')).toBe('other');
    expect(queueGroupOf(null)).toBe('other');
  });

  it('counts only pages, and only the groups in the payload', () => {
    expect(groupCount({ ...FACETS, market: 17 }, 'market')).toBe(17);
    expect(groupCount({ ...FACETS, market: -1 }, 'market')).toBe(0);
    expect(waitingPageCount({ ...FACETS, market: 17, company: 3 })).toBe(20);
  });

  it('derives the facts and page edits from total minus the page facets', () => {
    // The queue contract: sum(facets) + claims + edits === total, both lists capped.
    expect(factsAndEditsCount(232, { ...FACETS, company: 208 })).toBe(24);
    expect(factsAndEditsCount(208, { ...FACETS, company: 208 })).toBe(0);
    // A server that answered with fewer pages than its own count cannot make the
    // number negative: the row simply says nothing non-page is waiting.
    expect(factsAndEditsCount(2, { ...FACETS, company: 5 })).toBe(0);
  });

  it('gives each kind its own identity, so a shared id cannot collide', () => {
    expect(selectionKey({ kind: 'page', page_id: 'same', with_claims: true })).toBe('page:same');
    expect(selectionKey({ kind: 'claim', page_slug: 'slug', claim_id: 'same' })).toBe('claim:same');
    expect(selectionKey({ kind: 'edit', page_id: 'p', edit_id: 'same' })).toBe('edit:same');
  });
});

describe('the bulk accept run', () => {
  it('makes one preview and one decision per page, and accepts from the preview it fetched', async () => {
    const server = bulkServer([page(1), page(2)]);
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.previews).toEqual(['page:page-001', 'page:page-002']);
    expect(server.state.decisions).toEqual([
      { key: 'page:page-001', token: 'bp1:page:page-001' },
      { key: 'page:page-002', token: 'bp1:page:page-002' },
    ]);
    expect(result.accepted).toEqual({ pages: 2, facts: 0, edits: 0 });
    expect(result.already).toBe(0);
    expect(result.failed).toEqual([]);
  });

  it('accepts the facts waiting on accepted pages through their own preview and decision', async () => {
    const server = bulkServer([], { claims: [claim(1)] });
    const result = await startBulkAccept(everything(), server.deps, () => undefined).promise;
    expect(server.state.previews).toEqual(['claim:claim-001']);
    expect(server.state.decisions).toEqual([
      { key: 'claim:claim-001', token: 'bp1:claim:claim-001' },
    ]);
    expect(result.accepted).toEqual({ pages: 0, facts: 1, edits: 0 });
    expect(result.settled).toBe(1);
    // The claim selection is the one the single review card builds for a fact.
    expect(server.state.previews[0]).toBe('claim:claim-001');
  });

  it('accepts the edits to accepted pages through their own preview and decision', async () => {
    const server = bulkServer([], { edits: [edit(1)] });
    const result = await startBulkAccept(everything(), server.deps, () => undefined).promise;
    expect(server.state.previews).toEqual(['edit:edit-001']);
    expect(server.state.decisions).toEqual([{ key: 'edit:edit-001', token: 'bp1:edit:edit-001' }]);
    expect(result.accepted).toEqual({ pages: 0, facts: 0, edits: 1 });
  });

  it('settles pages, facts and edits in one run, and keeps reading until none are left', async () => {
    const server = bulkServer([page(1)], { claims: [claim(1), claim(2)], edits: [edit(1)] });
    const result = await startBulkAccept(
      plan({
        facts: true,
        edits: true,
        query: { q: '', group: 'company' },
        total: 4,
      }),
      server.deps,
      () => undefined
    ).promise;
    expect(result.accepted).toEqual({ pages: 1, facts: 2, edits: 1 });
    expect(result.settled).toBe(4);
    // The last read saw an empty scope and ended the facts/edits loop.
    expect(server.state.reads.filter(read => read === 'company').length).toBeGreaterThan(1);
    expect(server.state.claims).toEqual([]);
    expect(server.state.edits).toEqual([]);
  });

  it('leaves facts and edits alone when the person unticks their row', async () => {
    const server = bulkServer([page(1)], { claims: [claim(1)], edits: [edit(1)] });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.previews).toEqual(['page:page-001']);
    expect(result.accepted).toEqual({ pages: 1, facts: 0, edits: 0 });
    expect(result.settled).toBe(1);
  });

  it('settles facts and edits on their own when no page group is checked', async () => {
    const server = bulkServer([page(1)], { claims: [claim(1)] });
    const result = await startBulkAccept(
      plan({ groups: new Set<BrainQueueGroup>(), facts: true, edits: false, total: 1 }),
      server.deps,
      () => undefined
    ).promise;
    expect(server.state.previews).toEqual(['claim:claim-001']);
    expect(result.accepted).toEqual({ pages: 0, facts: 1, edits: 0 });
  });

  it("reads the facts and edits with the view's own query, so a search narrows them too", async () => {
    // A run that dropped `q` here would accept facts the admin's search hides.
    const reads: Array<Record<string, unknown>> = [];
    const acceptedTokens: string[] = [];
    const claims = [claim(1), claim(2)];
    const deps: BulkAcceptDeps = {
      fetchQueue: async query => {
        reads.push(query);
        const matched = claims.filter(row =>
          !query.q ? true : row.text.toLowerCase().includes(String(query.q).toLowerCase())
        );
        return {
          pages: [],
          claims: matched,
          edits: [],
          total: claims.length,
          truncated: false,
          facets: FACETS,
        };
      },
      fetchPreview: selection => Promise.resolve(previewFor(selectionKey(selection))),
      accept: (_selection, preview) => {
        acceptedTokens.push(preview.preview_token);
        return Promise.resolve(accepted());
      },
    };
    const result = await startBulkAccept(
      plan({
        groups: new Set<BrainQueueGroup>(),
        facts: true,
        edits: false,
        query: { q: 'new fact 2', group: '' },
        total: 1,
      }),
      deps,
      () => undefined
    ).promise;
    expect(reads.length).toBeGreaterThanOrEqual(2);
    expect(reads.every(read => read.q === 'new fact 2' && read.group === '')).toBe(true);
    expect(acceptedTokens).toEqual(['bp1:claim:claim-002']);
    expect(result.accepted).toEqual({ pages: 0, facts: 1, edits: 0 });
  });

  it('reads each checked group on its own, so a group behind an over-cap group is still reached', async () => {
    // 210 Company pages fill an unfiltered 200-row window; Other would never
    // appear in it. The run reads Other directly, which the server filters
    // before its cap, so the 57 pages the dialog promised are the 57 it accepts.
    const others = Array.from({ length: 57 }, (_, index) => page(300 + index, 'outcome'));
    const server = bulkServer([
      ...Array.from({ length: 210 }, (_, index) => page(index + 1)),
      ...others,
    ]);
    const result = await startBulkAccept(
      plan({
        groups: new Set<BrainQueueGroup>(['other']),
        query: { q: '', group: '' },
        total: 57,
      }),
      server.deps,
      () => undefined
    ).promise;
    expect(result.accepted.pages).toBe(57);
    expect(result.failed).toEqual([]);
    expect(result.settled).toBe(57);
    // Every read asked for Other; no Company page was previewed.
    expect(new Set(server.state.reads)).toEqual(new Set(['other']));
    expect(server.state.previews.every(id => id.startsWith('page:page-3'))).toBe(true);
  });

  it(`never has more than ${IN_FLIGHT_LIMIT} items in flight`, async () => {
    expect(BULK_ACCEPT_CONCURRENCY).toBe(IN_FLIGHT_LIMIT);
    let open = 0;
    let peak = 0;
    const gates = Array.from({ length: 6 }, () => deferred<void>());
    const server = bulkServer(
      Array.from({ length: 6 }, (_, index) => page(index + 1)),
      {
        preview: async key => {
          open += 1;
          peak = Math.max(peak, open);
          await gates[Math.min(open - 1, gates.length - 1)]!.promise;
          open -= 1;
          return previewFor(key);
        },
      }
    );
    const run = startBulkAccept(plan(), server.deps, () => undefined);
    await until(() => server.state.previews.length === IN_FLIGHT_LIMIT);
    // Exactly three started; the fourth waits for a slot.
    expect(server.state.previews).toHaveLength(IN_FLIGHT_LIMIT);
    await until(() => peak > 0);
    gates.forEach(gate => gate.resolve());
    const result = await run.promise;
    expect(result.accepted.pages).toBe(6);
    expect(peak).toBeLessThanOrEqual(IN_FLIGHT_LIMIT);
  });

  it('drains a group larger than the 200-row cap by reading it again', async () => {
    const server = bulkServer(Array.from({ length: 210 }, (_, index) => page(index + 1)));
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.reads).toEqual(['company', 'company', 'company']);
    expect(result.accepted.pages).toBe(210);
    expect(result.total).toBe(210);
  });

  it('counts a proposal that was already decided as already handled, not as an error', async () => {
    const server = bulkServer([page(1), page(2)], {
      preview: async pageId => {
        if (pageId === 'page:page-002') {
          // The server has it decided, so it is no longer pending.
          server.state.pages = server.state.pages.filter(row => row.page_id !== 'page-002');
          throw httpError(409);
        }
        return previewFor(pageId);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(result.accepted.pages).toBe(1);
    expect(result.already).toBe(1);
    expect(result.failed).toEqual([]);
    expect(server.state.decisions.map(entry => entry.key)).toEqual(['page:page-001']);
  });

  it('treats a proposal that is gone as already handled too', async () => {
    const server = bulkServer([page(1)], {
      accept: () => {
        throw httpError(404);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(result.already).toBe(1);
    expect(result.failed).toEqual([]);
  });

  it('retries a server error once and accepts when the retry answers', async () => {
    const server = bulkServer([page(1)], {
      accept: (_key, _preview, call) => {
        if (call === 1) throw httpError(503);
        return accepted();
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.previews).toHaveLength(2);
    expect(result.accepted.pages).toBe(1);
    expect(result.failed).toEqual([]);
  });

  it('retries a network failure once, and accepts when the retry answers', async () => {
    const server = bulkServer([page(1)], {
      preview: async pageId => {
        if (server.state.previews.length === 1) throw new TypeError('Failed to fetch');
        return previewFor(pageId);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.previews).toHaveLength(2);
    expect(result.accepted.pages).toBe(1);
    expect(result.failed).toEqual([]);
  });

  it('gives up after one retry when the network never answered', async () => {
    const server = bulkServer([page(1)], {
      preview: async () => {
        throw new TypeError('Failed to fetch');
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.previews).toHaveLength(2);
    expect(result.accepted.pages).toBe(0);
    expect(result.failed).toHaveLength(1);
    expect(result.failed[0]!.reason).toBe('This page could not be accepted. Try again.');
  });

  it('gives up on a page after one retry and keeps going', async () => {
    const server = bulkServer([page(1), page(2)], {
      accept: (key, _preview, call) => {
        if (key === 'page:page-001' && call <= 2) throw httpError(500);
        return accepted();
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(result.accepted.pages).toBe(1);
    expect(failedKeys(result)).toEqual(['page:page-001']);
    expect(result.failed[0]!.reason).toBe('This page could not be accepted. Try again.');
    // Two attempts for page-001, one for page-002.
    expect(server.state.decisions).toHaveLength(3);
  });

  it('retries a fact once, then reports it in the words of a fact', async () => {
    const server = bulkServer([], {
      claims: [claim(1)],
      accept: (_key, _preview, call) => {
        if (call <= 2) throw httpError(500);
        return accepted();
      },
    });
    const failed = await startBulkAccept(everything(), server.deps, () => undefined).promise;
    expect(failed.accepted.facts).toBe(0);
    expect(failed.failed[0]!.reason).toBe('This fact could not be accepted. Try again.');

    const second = bulkServer([], {
      claims: [claim(1)],
      accept: (_key, _preview, call) => {
        if (call === 1) throw httpError(503);
        return accepted();
      },
    });
    const result = await startBulkAccept(everything(), second.deps, () => undefined).promise;
    expect(second.state.previews).toHaveLength(2);
    expect(result.accepted.facts).toBe(1);
    expect(result.failed).toEqual([]);
  });

  it('reports a failed edit in the words of an edit', async () => {
    const server = bulkServer([], {
      edits: [edit(1)],
      preview: async () => {
        throw httpError(400);
      },
    });
    const result = await startBulkAccept(everything(), server.deps, () => undefined).promise;
    expect(result.failed[0]!.reason).toBe('This edit was refused, so it was not accepted.');
  });

  it('counts a retried decision that answers 409 as already handled, never as a second accept', async () => {
    // The first decision's write landed but its answer was lost; the retry
    // re-previews, the server refuses with 409, and the page is counted as
    // handled exactly once — not accepted twice.
    const server = bulkServer([page(1)], {
      accept: (_key, _preview, call) => {
        if (call === 1) throw httpError(500);
        throw httpError(409);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.decisions).toHaveLength(2);
    expect(result.accepted.pages).toBe(0);
    expect(result.already).toBe(1);
    expect(result.failed).toEqual([]);
  });

  it('never accepts a page whose preview did not parse', async () => {
    const server = bulkServer([page(1)], {
      preview: async () => {
        throw new Error('Brain response: preview.proposed.title is not text');
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.decisions).toHaveLength(0);
    expect(result.accepted.pages).toBe(0);
    expect(result.failed).toHaveLength(1);
    expect(result.failed[0]!.reason).toBe(
      'This page did not match what was reviewed, so it was not accepted.'
    );
  });

  it('never accepts a page a refused 4xx answered for, and says it was refused', async () => {
    const server = bulkServer([page(1)], {
      preview: async () => {
        throw httpError(400);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(result.accepted.pages).toBe(0);
    expect(result.failed[0]!.reason).toBe('This page was refused, so it was not accepted.');
  });

  it('stops after three failures in a row, and does not start the fourth item', async () => {
    const server = bulkServer([page(1), page(2), page(3), page(4)], {
      preview: async () => {
        throw httpError(400);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(result.failed).toHaveLength(3);
    expect(result.stop?.reason).toBe('consecutive_failures');
    expect(result.stop?.message).toBe(
      'Three items in a row could not be accepted. The run stopped.'
    );
    expect(server.state.previews).toHaveLength(3);
  });

  it('stops after three failing facts in a row, and starts no fourth fact', async () => {
    const server = bulkServer([], {
      claims: [claim(1), claim(2), claim(3), claim(4)],
      preview: async () => {
        throw httpError(400);
      },
    });
    const result = await startBulkAccept(everything(), server.deps, () => undefined).promise;
    expect(result.failed).toHaveLength(3);
    expect(result.stop?.reason).toBe('consecutive_failures');
    expect(server.state.previews).toHaveLength(3);
  });

  it('stops on a refusal and on a rate limit, with plain words', async () => {
    const refused = bulkServer([page(1), page(2)], {
      preview: async () => {
        throw httpError(403);
      },
    });
    const refusedResult = await startBulkAccept(plan(), refused.deps, () => undefined).promise;
    expect(refusedResult.stop?.reason).toBe('access');
    expect(refusedResult.stop?.message).toBe(
      'You no longer have access to accept proposals. The run stopped.'
    );
    expect(refusedResult.accepted.pages).toBe(0);
    // Items already dispatched are allowed to answer; the run dispatches no more.
    expect(refused.state.previews.length).toBeGreaterThanOrEqual(1);
    expect(refused.state.previews.length).toBeLessThanOrEqual(IN_FLIGHT_LIMIT);

    const limited = bulkServer([page(1), page(2)], {
      accept: () => {
        throw httpError(429);
      },
    });
    const limitedResult = await startBulkAccept(plan(), limited.deps, () => undefined).promise;
    expect(limitedResult.stop?.reason).toBe('rate_limited');
    expect(limitedResult.stop?.message).toBe('The server asked us to slow down. The run stopped.');
    expect(limitedResult.accepted.pages).toBe(0);
  });

  it('stops the whole run when a fact is refused, and counts no failure for it', async () => {
    const server = bulkServer([], {
      claims: [claim(1), claim(2)],
      preview: async () => {
        throw httpError(403);
      },
    });
    const result = await startBulkAccept(everything(), server.deps, () => undefined).promise;
    expect(result.stop?.reason).toBe('access');
    expect(result.failed).toEqual([]);
    expect(result.accepted.facts).toBe(0);
  });

  it('stops on a refusal that arrives on the retry, and counts no failure for it', async () => {
    const server = bulkServer([page(1)], {
      preview: async (_pageId, call) => {
        if (call === 1) throw httpError(503);
        throw httpError(403);
      },
    });
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(result.stop?.reason).toBe('access');
    expect(result.failed).toEqual([]);
    expect(result.accepted.pages).toBe(0);
  });

  it('stops when the waiting list cannot be read', async () => {
    const deps: BulkAcceptDeps = {
      fetchQueue: () => Promise.reject(httpError(503)),
      fetchPreview: () => Promise.resolve(previewFor('unused')),
      accept: () => Promise.resolve(accepted()),
    };
    const result = await startBulkAccept(plan(), deps, () => undefined).promise;
    expect(result.stop?.reason).toBe('queue_unavailable');
    expect(result.stop?.message).toBe(
      'The list of waiting items could not be read. The run stopped.'
    );
    expect(result.accepted.pages).toBe(0);
  });

  it('finishes the items already in flight when a person stops, and starts no new ones', async () => {
    const gates = Array.from({ length: IN_FLIGHT_LIMIT }, () => deferred<void>());
    let call = 0;
    const server = bulkServer(
      Array.from({ length: 5 }, (_, index) => page(index + 1)),
      {
        preview: async pageId => {
          const gate = gates[Math.min(call, gates.length - 1)]!;
          call += 1;
          await gate.promise;
          return previewFor(pageId);
        },
      }
    );
    const run = startBulkAccept(plan(), server.deps, () => undefined);
    await until(() => server.state.previews.length === IN_FLIGHT_LIMIT);
    run.stop();
    gates.forEach(gate => gate.resolve());
    const result = await run.promise;
    expect(server.state.previews).toHaveLength(IN_FLIGHT_LIMIT);
    expect(result.accepted.pages).toBe(IN_FLIGHT_LIMIT);
    expect(result.stop?.reason).toBe('stopped');
    expect(result.stop?.message).toBe(
      'You stopped the run. What was already accepted stays accepted.'
    );
  });

  it('retries only the items that failed when asked to try again, facts and edits included', async () => {
    const first = bulkServer([page(1)], {
      claims: [claim(1), claim(2)],
      edits: [edit(1)],
      preview: async key => {
        // One page and one fact fail; the other fact and the edit never start
        // because the run's own failure rules do not apply to a refused 400 —
        // so the test asks the retry about exactly the two that were tried.
        if (key === 'page:page-001') throw httpError(400);
        if (key === 'claim:claim-001') throw httpError(400);
        return previewFor(key);
      },
    });
    const firstResult = await startBulkAccept(
      plan({ facts: true, edits: true, total: 4 }),
      first.deps,
      () => undefined
    ).promise;
    expect(failedKeys(firstResult)).toEqual(['page:page-001', 'claim:claim-001']);
    expect(firstResult.accepted).toEqual({ pages: 0, facts: 1, edits: 1 });

    const retry = bulkServer([page(1)], {
      claims: [claim(1), claim(2)],
      edits: [edit(1)],
    });
    const second = await startBulkAccept(
      plan({
        facts: true,
        edits: true,
        total: firstResult.failed.length,
        retry: firstResult.failed,
      }),
      retry.deps,
      () => undefined
    ).promise;
    // Only the two failed selections were previewed again.
    expect(retry.state.previews).toEqual(['page:page-001', 'claim:claim-001']);
    expect(second.accepted).toEqual({ pages: 1, facts: 1, edits: 0 });
  });

  it('reports a retried item the read window did not contain as still waiting, never as gone', async () => {
    const retry = bulkServer([page(1), page(2)]);
    const result = await startBulkAccept(
      plan({
        total: 1,
        retry: [
          {
            selection: { kind: 'claim', page_slug: 'gone', claim_id: 'claim-999' },
            title: 'A fact outside the window',
            reason: 'x',
          },
        ],
        facts: true,
      }),
      retry.deps,
      () => undefined
    ).promise;
    expect(retry.state.previews).toEqual([]);
    expect(result.failed).toHaveLength(1);
    expect(failedKeys(result)).toEqual(['claim:claim-999']);
    expect(result.failed[0]!.title).toBe('A fact outside the window');
    expect(result.failed[0]!.reason).toBe(
      'This fact is still waiting: it was not in the list of items this run read.'
    );
  });

  it('says a retried item was not tried when the run stopped before reaching it', async () => {
    // One row is in the window and refuses; the run stops before reading again.
    // The second retry entry is therefore not explained by the window at all.
    const retry = bulkServer([page(1)], {
      preview: async () => {
        throw httpError(403);
      },
    });
    const result = await startBulkAccept(
      plan({
        total: 2,
        retry: [
          {
            selection: { kind: 'page', page_id: 'page-001', with_claims: true },
            title: 'One',
            reason: 'x',
          },
          {
            selection: { kind: 'edit', page_id: 'p', edit_id: 'edit-002' },
            title: 'Two',
            reason: 'x',
          },
        ],
        edits: true,
      }),
      retry.deps,
      () => undefined
    ).promise;
    expect(result.stop?.reason).toBe('access');
    expect(failedKeys(result)).toEqual(['edit:edit-002']);
    expect(result.failed[0]!.reason).toBe('This edit was not tried because the run stopped first.');
  });

  it('reports progress after every item, with a total that never falls behind what it did', async () => {
    const seen: BulkAcceptProgress[] = [];
    const server = bulkServer([page(1), page(2)]);
    await startBulkAccept(plan({ total: 1 }), server.deps, progress => seen.push(progress)).promise;
    expect(seen.map(entry => entry.settled)).toContain(1);
    expect(seen.every(entry => entry.total >= entry.settled)).toBe(true);
    expect(seen[seen.length - 1]!.total).toBe(2);
    expect(acceptedTotal(seen[seen.length - 1]!.accepted)).toBe(2);
  });

  it('never accepts a page from a group the person did not check, even if the server ignored the filter', async () => {
    const company = page(1);
    const previews: string[] = [];
    const deps: BulkAcceptDeps = {
      fetchQueue: async () => ({
        pages: [company],
        claims: [],
        edits: [],
        total: 1,
        truncated: false,
        facets: { ...FACETS, company: 1 },
      }),
      fetchPreview: selection => {
        previews.push(selectionKey(selection));
        return Promise.resolve(previewFor('page:page-001'));
      },
      accept: () => Promise.resolve(accepted()),
    };
    const result = await startBulkAccept(
      plan({ groups: new Set<BrainQueueGroup>(['other']), total: 0 }),
      deps,
      () => undefined
    ).promise;
    expect(previews).toEqual([]);
    expect(result.accepted.pages).toBe(0);
    expect(result.settled).toBe(0);
  });

  it('does nothing when nothing is selected', async () => {
    const server = bulkServer([page(1)], { claims: [claim(1)], edits: [edit(1)] });
    const result = await startBulkAccept(
      plan({ groups: new Set<BrainQueueGroup>(), total: 0 }),
      server.deps,
      () => undefined
    ).promise;
    expect(server.state.reads).toHaveLength(0);
    expect(result.accepted).toEqual({ pages: 0, facts: 0, edits: 0 });
  });
});

describe('how a broken answer is described', () => {
  it('calls a 2xx whose body could not be read unreadable, not a mismatch', () => {
    expect(
      classifyBulkAnswer(
        new ApiClientError('The server response could not be read (HTTP 200).', 200, null)
      )
    ).toEqual({
      kind: 'permanent',
      reason: 'The answer about this page could not be read, so it was not accepted.',
    });
  });

  it('names the kind the answer was about', () => {
    expect(classifyBulkAnswer(new ApiClientError('refused', 400, null), 'claim')).toEqual({
      kind: 'permanent',
      reason: 'This fact was refused, so it was not accepted.',
    });
    expect(classifyBulkAnswer(new ApiClientError('refused', 400, null), 'edit')).toEqual({
      kind: 'permanent',
      reason: 'This edit was refused, so it was not accepted.',
    });
  });
});

describe('the per-request deadline', () => {
  it('rejects a request that outlives it, and clears its timer', async () => {
    vi.useFakeTimers();
    try {
      const never = new Promise<never>(() => undefined);
      const raced = withDeadline(never, 1_000);
      const assertion = expect(raced).rejects.toThrow('deadline');
      await vi.advanceTimersByTimeAsync(1_000);
      await assertion;
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it('passes a value that arrives in time straight through', async () => {
    await expect(withDeadline(Promise.resolve('ok'), 1_000)).resolves.toBe('ok');
  });

  it('is the documented default when the caller sets none', () => {
    expect(BULK_ACCEPT_DEADLINE_MS).toBe(20_000);
  });

  it('counts a timed-out page as retryable, then failed in plain words', async () => {
    const server = bulkServer([page(1)], { deadlineMs: 5 });
    server.deps.fetchPreview = () => new Promise<BrainProposalPreview>(() => undefined);
    const result = await startBulkAccept(plan(), server.deps, () => undefined).promise;
    expect(server.state.decisions).toHaveLength(0);
    expect(result.failed[0]!.reason).toBe(
      'This page took too long to answer, so it was not accepted.'
    );
  });
});

describe('the receipt sentence', () => {
  it('counts what was accepted by kind, in the order a person checks it', () => {
    expect(
      bulkAcceptDoneSentence({
        accepted: { pages: 140, facts: 3, edits: 2 },
        already: 1,
        failed: [],
        settled: 146,
        total: 146,
        stop: null,
      })
    ).toBe('Accepted 140 pages, 3 facts, 2 edits. 1 was already handled. 0 failed.');
    expect(
      bulkAcceptDoneSentence({
        accepted: { pages: 208, facts: 0, edits: 0 },
        already: 2,
        failed: [],
        settled: 210,
        total: 210,
        stop: null,
      })
    ).toBe('Accepted 208 pages. 2 were already handled. 0 failed.');
    expect(
      bulkAcceptDoneSentence({
        accepted: { pages: 1, facts: 1, edits: 0 },
        already: 1,
        failed: [
          {
            selection: { kind: 'page', page_id: 'page-1', with_claims: true },
            title: 'One',
            reason: 'This page could not be accepted. Try again.',
          },
        ],
        settled: 3,
        total: 3,
        stop: null,
      })
    ).toBe('Accepted 1 page, 1 fact. 1 was already handled. 1 failed.');
    expect(
      bulkAcceptDoneSentence({
        accepted: { pages: 0, facts: 0, edits: 0 },
        already: 2,
        failed: [],
        settled: 2,
        total: 2,
        stop: null,
      })
    ).toBe('Accepted nothing. 2 were already handled. 0 failed.');
  });

  it('is what the run hands back', async () => {
    const server = bulkServer([page(1)]);
    const result = await startBulkAccept(plan({ total: 1 }), server.deps, () => undefined).promise;
    expect(bulkAcceptDoneSentence(result)).toBe(
      'Accepted 1 page. 0 were already handled. 0 failed.'
    );
  });
});
