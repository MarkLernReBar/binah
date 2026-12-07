import { ApiClientError } from '@/data/apiClient';
import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  batchLinksFixture,
  collectionState,
  pendingFixture,
  readerFixture,
} from './companyBrainReaderFixtures';
import { formatAuthorityLabel } from './CompanyBrainTree';
import { documentLinkPages, type PageDestination } from './companyBrainReaderState';
import { useCompanyBrainReader } from './useCompanyBrainReader';
import * as adapter from './wikiCatalogAdapter';
import type { LinkPage, ReaderResult } from './wikiCatalogContracts';
vi.mock('./wikiCatalogAdapter', async original => ({
  ...(await original<typeof import('./wikiCatalogAdapter')>()),
  fetchWikiCatalogPage: vi.fn(),
  resolveWikiCatalogPage: vi.fn(),
  fetchWikiCatalogHistory: vi.fn(),
  fetchWikiCatalogLinks: vi.fn(),
}));
const read = vi.mocked(adapter.fetchWikiCatalogPage);
const resolve = vi.mocked(adapter.resolveWikiCatalogPage);
const selector: PageDestination = {
  kind: 'page',
  pageKey: 'article:company',
  revision: null,
  focusClaim: null,
};
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}
beforeEach(() => {
  vi.resetAllMocks();
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe('Company Brain bounded first read FR01–FR22', () => {
  it('FR01/15/18 stops at the first partial Ready, without content/history/graph work or mutations', async () => {
    read
      .mockResolvedValueOnce(pendingFixture('a'))
      .mockResolvedValueOnce(pendingFixture('b'))
      .mockResolvedValueOnce(readerFixture({ complete: false }));
    const { result } = renderHook(() => useCompanyBrainReader('org:user:admin'));
    await act(() => result.current.open(selector));
    expect(read).toHaveBeenCalledTimes(3);
    expect(read.mock.calls[1][1]).toMatchObject({
      cursor: 'a',
      expectedState: { scope_token: 'private-a' },
    });
    expect(read.mock.calls[2][1]).toMatchObject({
      cursor: 'b',
      expectedState: { scope_token: 'private-b' },
    });
    expect(result.current.state.status).toBe('readable_partial');
    expect(adapter.fetchWikiCatalogHistory).not.toHaveBeenCalled();
    expect(adapter.fetchWikiCatalogLinks).not.toHaveBeenCalled();
  });
  it.each([14, 16])('FR03/22 accepts Ready on request %i before deadline', async count => {
    let calls = 0;
    read.mockImplementation(async () =>
      ++calls === count ? readerFixture({ complete: false }) : pendingFixture(`cursor-${calls}`)
    );
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    expect(read).toHaveBeenCalledTimes(count);
    expect(result.current.state.status).toBe('readable_partial');
  });
  it('FR02/22 shares alias and page budget without forwarding resolve token to page reads', async () => {
    resolve
      .mockResolvedValueOnce({
        status: 'incomplete',
        next_cursor: 'resolve-a',
        scope_token: 'resolve-token',
      })
      .mockResolvedValueOnce({
        status: 'resolved',
        page_key: selector.pageKey,
        alias_from: 'company',
        focus_claim: null,
        requested_revision: null,
        current_revision: readerFixture().current_revision,
        read_state: collectionState('resolve'),
      });
    let calls = 0;
    read.mockImplementation(async () =>
      ++calls === 14 ? readerFixture({ complete: false }) : pendingFixture(`native-${calls}`)
    );
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() =>
      result.current.open({ ...selector, pageKey: 'company', addressKind: 'wiki_subject' })
    );
    expect(resolve).toHaveBeenCalledTimes(2);
    expect(read).toHaveBeenCalledTimes(14);
    expect(read.mock.calls[0][1]?.expectedState).toBeUndefined();
    expect(result.current.state.status).toBe('readable_partial');
  });
  it('FR04/08/13 stops after sixteen distinct cursors and resumes only by explicit action', async () => {
    let calls = 0;
    read.mockImplementation(async () => pendingFixture(`random-${++calls}`));
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    expect(read).toHaveBeenCalledTimes(16);
    expect(result.current.state).toMatchObject({ status: 'limited', busy: false, document: null });
    read.mockResolvedValueOnce(readerFixture());
    await act(async () => {
      result.current.continueOpening();
      await Promise.resolve();
    });
    expect(read).toHaveBeenCalledTimes(17);
    expect(read.mock.calls[16][1]).toMatchObject({
      cursor: 'random-16',
      expectedState: { scope_token: 'private-random-16' },
    });
    expect(result.current.state.status).toBe('delivery_complete');
  });
  it('FR04 retains a resolved selector when the last permitted request resolves an alias', async () => {
    let calls = 0;
    resolve.mockImplementation(async () =>
      ++calls === 16
        ? {
            status: 'resolved',
            page_key: selector.pageKey,
            alias_from: 'company',
            focus_claim: null,
            requested_revision: null,
            current_revision: readerFixture().current_revision,
            read_state: collectionState('resolve'),
          }
        : { status: 'incomplete', next_cursor: `alias-${calls}`, scope_token: `token-${calls}` }
    );
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() =>
      result.current.open({ ...selector, pageKey: 'company', addressKind: 'wiki_subject' })
    );
    expect(read).not.toHaveBeenCalled();
    expect(result.current.state.status).toBe('limited');
    read.mockResolvedValueOnce(readerFixture());
    await act(async () => {
      result.current.continueOpening();
      await Promise.resolve();
    });
    expect(read.mock.calls[0][0]).toBe(selector.pageKey);
    expect(resolve).toHaveBeenCalledTimes(16);
  });
  it.each([9999, 10000, 10001])(
    'FR05 checks monotonic deadline through validation at %ims even with delayed timer',
    async elapsed => {
      let clock = 0;
      vi.spyOn(performance, 'now').mockImplementation(() => clock);
      read.mockImplementation(async () => {
        clock = elapsed;
        return readerFixture();
      });
      const { result } = renderHook(() => useCompanyBrainReader('org:user'));
      await act(() => result.current.open(selector));
      expect(result.current.state.status).toBe(elapsed < 10000 ? 'delivery_complete' : 'limited');
      expect(result.current.state.busy).toBe(false);
    }
  );
  it('FR05 gives an explicit continuation a longer bound so a slow read still arrives', async () => {
    let clock = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => clock);
    let attempt = 0;
    read.mockImplementation(async () => {
      attempt += 1;
      // The first attempt answers past the first bound; the continuation answers past the
      // point a restarted bound would have expired too, so only a genuinely extended
      // attempt can deliver this page.
      clock = attempt === 1 ? 10_500 : 25_000;
      return readerFixture({ text: 'slow body' });
    });
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    expect(result.current.state).toMatchObject({ status: 'limited', document: null });
    const stopped = result.current.state.message;
    await act(() => result.current.continueOpening());
    expect(read).toHaveBeenCalledTimes(2);
    expect(result.current.state.status).toBe('delivery_complete');
    expect(result.current.state.document?.page.content).toMatchObject({ markdown: 'slow body' });
    expect(stopped).toMatch(/Continue opening allows 20 seconds/);
  });
  it('stops offering a continuation once the extended attempts are spent, and names why', async () => {
    let clock = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => clock);
    read.mockImplementation(async () => {
      // Every attempt answers after its own bound, so no bound short of the last can help.
      clock += 60_000;
      return readerFixture();
    });
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    expect(result.current.state.status).toBe('limited');
    await act(() => result.current.continueOpening());
    expect(result.current.state.status).toBe('limited');
    await act(() => result.current.continueOpening());
    expect(result.current.state).toMatchObject({ status: 'unreadable', busy: false });
    expect(result.current.state.message).toMatch(/did not open after 3 attempts over 70 seconds/);
    await act(() => result.current.continueOpening());
    // The affordance is gone with the budget: a fourth attempt is never issued.
    expect(read).toHaveBeenCalledTimes(3);
  });
  it('never lets a newly opened page inherit the attempts a previous read spent', async () => {
    let clock = 0;
    vi.spyOn(performance, 'now').mockImplementation(() => clock);
    const other: PageDestination = {
      kind: 'page',
      pageKey: 'article:other',
      revision: null,
      focusClaim: null,
    };
    let calls = 0;
    read.mockImplementation(async () => {
      calls += 1;
      // The first page answers past its first bound, then delivers on one continuation.
      if (calls === 1) clock += 10_500;
      else if (calls === 2) clock += 12_000;
      // The second page answers 15 s into its own first attempt: slower than a first bound and
      // faster than a continuation's, so inheriting one would deliver where a first read stops.
      // After that it answers past any bound, so it can spend its own attempts one by one.
      else if (calls === 3) clock += 15_000;
      else clock += 60_000;
      return calls <= 2
        ? readerFixture()
        : readerFixture({ pageKey: other.pageKey, title: 'Other page' });
    });
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    expect(result.current.state.status).toBe('limited');
    await act(() => result.current.continueOpening());
    expect(result.current.state.status).toBe('delivery_complete');
    // A second page opened now must be read on the first bound, not on the longer attempt the
    // previous page bought; inheriting it would deliver here.
    await act(() => result.current.open(other));
    expect(result.current.state).toMatchObject({ status: 'limited', document: null });
    expect(result.current.state.message).toMatch(/Continue opening allows 20 seconds/);
    // And it keeps all three attempts of its own: the previous read's spend is not charged here.
    await act(() => result.current.continueOpening());
    expect(result.current.state.status).toBe('limited');
    await act(() => result.current.continueOpening());
    expect(result.current.state.status).toBe('unreadable');
  });
  it('FR06 exits busy for a hung abort-ignoring request and ignores its late Ready', async () => {
    vi.useFakeTimers();
    const pending = deferred<ReaderResult>();
    read.mockReturnValue(pending.promise);
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    act(() => {
      void result.current.open(selector);
    });
    await act(() => vi.advanceTimersByTimeAsync(10000));
    expect(result.current.state).toMatchObject({ status: 'limited', busy: false, document: null });
    expect(read.mock.calls[0][1]?.signal?.aborted).toBe(true);
    await act(async () => pending.resolve(readerFixture()));
    expect(result.current.state.status).toBe('limited');
    expect(read).toHaveBeenCalledTimes(1);
  });
  it('FR07 cancel discards checkpoint and a new explicit open starts from zero', async () => {
    const pending = deferred<ReaderResult>();
    read.mockResolvedValueOnce(pendingFixture('checkpoint')).mockReturnValueOnce(pending.promise);
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(async () => {
      void result.current.open(selector);
      await Promise.resolve();
    });
    act(() => result.current.cancel());
    expect(result.current.state.status).toBe('cancelled');
    read.mockResolvedValueOnce(readerFixture({ text: 'new' }));
    await act(() => result.current.open(selector));
    await act(async () => pending.resolve(readerFixture({ text: 'late' })));
    expect(read.mock.calls[2][1]?.cursor).toBeUndefined();
    expect(result.current.state.document?.page.content).toMatchObject({ markdown: 'new' });
  });
  it('FR09 clears on identity change and never restarts on identity regain', async () => {
    const pending = deferred<ReaderResult>();
    read.mockReturnValue(pending.promise);
    const { result, rerender } = renderHook(({ scope }) => useCompanyBrainReader(scope), {
      initialProps: { scope: 'org:a' },
    });
    act(() => {
      void result.current.open(selector);
    });
    rerender({ scope: 'org:b' });
    await act(async () => pending.resolve(readerFixture()));
    expect(result.current.state.document).toBeNull();
    rerender({ scope: 'org:a' });
    expect(read).toHaveBeenCalledTimes(1);
  });
  it.each([401, 403, 404, 409, 429, 500])(
    'FR10 stops HTTP %i without retry, renewal or fallback',
    async status => {
      read
        .mockResolvedValueOnce(pendingFixture('checked'))
        .mockRejectedValueOnce(new ApiClientError('Private upstream detail', status, {}));
      const { result } = renderHook(() => useCompanyBrainReader('org:user'));
      await act(() => result.current.open(selector));
      expect(read).toHaveBeenCalledTimes(2);
      expect(result.current.state.document).toBeNull();
      expect(result.current.state.busy).toBe(false);
      expect(result.current.state.message).not.toContain('Private');
      act(() => {
        window.dispatchEvent(new Event('focus'));
        window.dispatchEvent(new Event('online'));
      });
      expect(read).toHaveBeenCalledTimes(2);
    }
  );
  it.each([new TypeError('network'), new adapter.CatalogProtocolError('response')])(
    'FR11 surfaces failures without focus/reconnect retry',
    async error => {
      read.mockRejectedValueOnce(error);
      const { result } = renderHook(() => useCompanyBrainReader('org:user'));
      await act(() => result.current.open(selector));
      expect(result.current.state.document).toBeNull();
      expect(read).toHaveBeenCalledTimes(1);
    }
  );
  it.each([[['a', 'a']], [['a', 'b', 'a']]])(
    'FR12 refuses repeated cursors even if tokens rotate: %j',
    async cursors => {
      for (const [i, cursor] of cursors.entries())
        read.mockResolvedValueOnce({ ...pendingFixture(cursor), scope_token: `rotated-${i}` });
      const { result } = renderHook(() => useCompanyBrainReader('org:user'));
      await act(() => result.current.open(selector));
      expect(result.current.state.status).toBe('stale');
      expect(read).toHaveBeenCalledTimes(cursors.length);
    }
  );
  it('FR14 disposes a readable prefix if continuation returns Pending', async () => {
    read
      .mockResolvedValueOnce(readerFixture({ complete: false }))
      .mockResolvedValueOnce(pendingFixture('no-longer-valid'));
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    await act(async () => {
      result.current.loadMore();
      await Promise.resolve();
    });
    expect(result.current.state).toMatchObject({ status: 'stale', document: null });
    expect(read).toHaveBeenCalledTimes(2);
  });
  it('FR16 preserves exact historical revision after cancel and retry', async () => {
    const revision = {
      kind: 'article' as const,
      subject_key: selector.pageKey,
      revision_number: 4,
    };
    const target = { ...selector, revision };
    read.mockResolvedValue(readerFixture({ revision, historical: true }));
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(target));
    act(() => result.current.cancel());
    await act(() => result.current.open(target));
    expect(read.mock.calls.every(call => call[1]?.revision === revision)).toBe(true);
  });
  it('FR17 duplicate activation and rerender do not reset the active burst', async () => {
    const pending = deferred<ReaderResult>();
    read.mockReturnValue(pending.promise);
    const { result, rerender } = renderHook(() => useCompanyBrainReader('org:user'));
    act(() => {
      void result.current.open(selector);
      void result.current.open(selector);
    });
    rerender();
    expect(read).toHaveBeenCalledTimes(1);
    await act(async () => pending.resolve(readerFixture()));
  });
  it('FR20 loads history and links only once per explicit action', async () => {
    read.mockResolvedValue(readerFixture());
    vi.mocked(adapter.fetchWikiCatalogHistory).mockResolvedValue({
      scope: 'article',
      entries: [],
      pagination: { limit: 50, next_cursor: 'more-history', complete: false },
      read_state: collectionState('history'),
    });
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    expect(adapter.fetchWikiCatalogHistory).not.toHaveBeenCalled();
    await act(async () => {
      result.current.loadHistory();
      await Promise.resolve();
    });
    expect(adapter.fetchWikiCatalogHistory).toHaveBeenCalledTimes(1);
    expect(result.current.history?.pagination.complete).toBe(false);
  });
});

describe('S2 wire continuation regressions', () => {
  it('accepts a distinct batch fingerprint and retains original sources on continuation', async () => {
    const page = readerFixture();
    const {
      page_key,
      displayed_revision,
      current_revision,
      content_window_index,
      body_hash,
      link_basis_hash,
      temporal_basis,
    } = page.read_state;
    const state = {
      version: page.read_state.version,
      observed_at: page.read_state.observed_at,
      scope_token: 'batch-token',
      kind: 'batch_links' as const,
      query_hash: 'batch-query',
      sources: [
        {
          page_key,
          displayed_revision,
          current_revision,
          content_window_index,
          body_hash,
          link_basis_hash,
          temporal_basis,
        },
      ],
      library_fingerprint: 'ordered-sources-digest',
    };
    const response = {
      ...page.links,
      read_state: state,
      pagination: { limit: 100, complete: false, next_cursor: 'batch-next' },
      truncated: true,
    };
    read.mockResolvedValue(page);
    vi.mocked(adapter.fetchWikiCatalogLinks)
      .mockResolvedValueOnce(response)
      .mockResolvedValueOnce({
        ...response,
        pagination: { limit: 100, complete: true, next_cursor: null },
        truncated: false,
      });
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    await act(async () => result.current.loadLinks('outgoing'));
    expect(result.current.state.document).not.toBeNull();
    expect(result.current.context?.latest.read_state.library_fingerprint).toBe(
      'ordered-sources-digest'
    );
    await act(async () => result.current.loadLinks('outgoing', true));
    expect(adapter.fetchWikiCatalogLinks).toHaveBeenLastCalledWith(
      [page.entry.page_key],
      expect.objectContaining({
        sourceStates: [page.read_state],
        cursor: 'batch-next',
        expectedState: state,
      })
    );
    expect(result.current.context?.pages).toHaveLength(2);
  });
  it('appends history pages whose response fingerprints change', async () => {
    const page = readerFixture();
    read.mockResolvedValue(page);
    const history = {
      scope: 'article' as const,
      entries: [
        {
          revision: page.displayed_revision,
          previous_revision: null,
          created_at: '2026-10-11T12:00:00Z',
          actor: null,
          reason_preview: null,
          is_current: true,
        },
      ],
      pagination: { limit: 50, complete: false, next_cursor: 'older' },
      read_state: collectionState('history'),
    };
    vi.mocked(adapter.fetchWikiCatalogHistory)
      .mockResolvedValueOnce(history)
      .mockResolvedValueOnce({
        ...history,
        entries: [
          {
            ...history.entries[0],
            revision: { kind: 'article', subject_key: page.entry.page_key, revision_number: 2 },
            is_current: false,
          },
        ],
        read_state: {
          ...history.read_state,
          library_fingerprint: 'second-response-digest',
          scope_token: 'next-token',
        },
        pagination: { limit: 50, complete: true, next_cursor: null },
      });
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    await act(async () => result.current.loadHistory());
    await act(async () => result.current.loadHistory(true));
    expect(result.current.history?.entries).toHaveLength(2);
    expect(result.current.state.document).not.toBeNull();
  });
});

it.each(['direction', 'source-order', 'window', 'revision', 'body', 'source-count'])(
  'rejects batch %s drift without retaining content or context',
  async violation => {
    const first = readerFixture({ text: 'one', complete: false });
    const second = readerFixture({ text: 'two', start: 3, index: 1 });
    read.mockResolvedValueOnce(first).mockResolvedValueOnce(second);
    const response = batchLinksFixture([first.read_state, second.read_state]);
    if (response.read_state.kind !== 'batch_links') throw new Error('Expected batch');
    if (violation === 'direction') response.direction = 'graph';
    if (violation === 'source-order') response.read_state.sources.reverse();
    if (violation === 'source-count') response.read_state.sources.pop();
    if (violation === 'window') response.read_state.sources[0].content_window_index = 20;
    if (violation === 'revision')
      response.read_state.sources[0].displayed_revision = {
        kind: 'article',
        subject_key: first.entry.page_key,
        revision_number: 2,
      };
    if (violation === 'body') response.read_state.sources[0].body_hash = 'different';
    vi.mocked(adapter.fetchWikiCatalogLinks).mockResolvedValueOnce(response);
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    await act(async () => result.current.loadMore());
    await act(async () => result.current.loadLinks('outgoing'));
    expect(result.current.state).toMatchObject({ status: 'stale', document: null });
    expect(result.current.context).toBeNull();
  }
);

it.each(['query', 'fingerprint', 'cycle'])('rejects continued batch %s drift', async violation => {
  const page = readerFixture();
  read.mockResolvedValue(page);
  const first = batchLinksFixture([page.read_state], [], 'graph', 'a');
  const second = batchLinksFixture([page.read_state], [], 'graph', 'b');
  const third = batchLinksFixture([page.read_state], [], 'graph', 'a');
  if (second.read_state.kind !== 'batch_links') throw new Error('Expected batch');
  if (violation === 'query') second.read_state.query_hash = 'wrong';
  if (violation === 'fingerprint') second.read_state.library_fingerprint = 'wrong';
  vi.mocked(adapter.fetchWikiCatalogLinks)
    .mockResolvedValueOnce(first)
    .mockResolvedValueOnce(second)
    .mockResolvedValueOnce(third);
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  await act(async () => result.current.loadLinks('graph'));
  await act(async () => result.current.loadLinks('graph', true));
  if (violation === 'cycle') await act(async () => result.current.loadLinks('graph', true));
  expect(result.current.state.status).toBe('stale');
  expect(result.current.context).toBeNull();
});

it('uses original source tokens for a continuation and newly loaded windows for an explicit refresh', async () => {
  const first = readerFixture({ text: 'one', complete: false });
  const second = readerFixture({ text: 'two', start: 3, index: 1 });
  read.mockResolvedValueOnce(first).mockResolvedValueOnce(second);
  vi.mocked(adapter.fetchWikiCatalogLinks)
    .mockResolvedValueOnce(batchLinksFixture([first.read_state], [], 'outgoing', 'next'))
    .mockResolvedValueOnce(batchLinksFixture([first.read_state]))
    .mockResolvedValueOnce(batchLinksFixture([first.read_state, second.read_state]));
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  await act(async () => result.current.loadLinks('outgoing'));
  await act(async () => result.current.loadMore());
  await act(async () => result.current.loadLinks('outgoing', true));
  expect(adapter.fetchWikiCatalogLinks).toHaveBeenLastCalledWith(
    [first.entry.page_key],
    expect.objectContaining({ sourceStates: [first.read_state] })
  );
  expect(result.current.state.document?.windows[1].links).toEqual(second.links);
  await act(async () => result.current.loadLinks('outgoing'));
  expect(adapter.fetchWikiCatalogLinks).toHaveBeenLastCalledWith(
    [first.entry.page_key, second.entry.page_key],
    expect.objectContaining({
      sourceStates: [first.read_state, second.read_state],
      cursor: undefined,
      expectedState: undefined,
    })
  );
  expect(result.current.context?.pages).toHaveLength(1);
  expect(result.current.state.document?.windows.map(window => window.state)).toEqual([
    first.read_state,
    second.read_state,
  ]);
});

it('cancels a late auxiliary link response before it can add content, graph or actions', async () => {
  const page = readerFixture();
  const pending = deferred<LinkPage>();
  read.mockResolvedValue(page);
  vi.mocked(adapter.fetchWikiCatalogLinks).mockReturnValueOnce(pending.promise);
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  act(() => result.current.loadLinks('incoming'));
  act(() => result.current.clear());
  expect(vi.mocked(adapter.fetchWikiCatalogLinks).mock.calls[0][1]?.signal?.aborted).toBe(true);
  await act(async () => pending.resolve(batchLinksFixture([page.read_state], [], 'incoming')));
  expect(result.current.state.document).toBeNull();
  expect(result.current.context).toBeNull();
  expect(result.current.state.busy).toBe(false);
});

it.each([401, 403, 404, 409, 500])(
  'handles an explicit link HTTP %i without retry or hidden fallback',
  async status => {
    read.mockResolvedValue(readerFixture());
    vi.mocked(adapter.fetchWikiCatalogLinks).mockRejectedValueOnce(
      new ApiClientError('private detail', status, {})
    );
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    await act(async () => result.current.loadLinks('incoming'));
    expect(result.current.state.document === null).toBe(status !== 500);
    expect(result.current.context).toBeNull();
    expect(result.current.state.busy).toBe(false);
    // A links failure is its own typed state (retry offered), not the content error line.
    expect(result.current.auxiliaryError).toBe('');
    expect(result.current.linksOperation).toMatchObject(
      status === 500
        ? { phase: 'failed', direction: 'incoming', httpStatus: 500, attempt: 1, retry: true }
        : { phase: 'idle' }
    );
    expect(adapter.fetchWikiCatalogLinks).toHaveBeenCalledTimes(1);
  }
);

it.each(['purpose', 'query', 'scope', 'cycle'])(
  'rejects history %s drift without keeping the displayed document',
  async violation => {
    read.mockResolvedValue(readerFixture());
    const history = {
      scope: 'article' as const,
      entries: [],
      pagination: { limit: 50, complete: false, next_cursor: 'a' },
      read_state: collectionState('history'),
    };
    const next = {
      ...history,
      pagination: { ...history.pagination, next_cursor: 'b' },
      read_state: { ...history.read_state, library_fingerprint: 'changed' },
    };
    if (violation === 'purpose') next.read_state.purpose = 'catalog';
    if (violation === 'query') next.read_state.query_hash = 'wrong';
    vi.mocked(adapter.fetchWikiCatalogHistory)
      .mockResolvedValueOnce(history)
      .mockResolvedValueOnce(violation === 'scope' ? { ...next, scope: 'document' } : next)
      .mockResolvedValueOnce(history);
    const { result } = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => result.current.open(selector));
    await act(async () => result.current.loadHistory());
    await act(async () => result.current.loadHistory(true));
    if (violation === 'cycle') await act(async () => result.current.loadHistory(true));
    expect(result.current.state.status).toBe('stale');
    expect(result.current.history).toBeNull();
  }
);

it('rejects an incoming edge bound to the wrong target revision', async () => {
  const page = readerFixture();
  read.mockResolvedValue(page);
  const response = batchLinksFixture(
    [page.read_state],
    [
      {
        origin: 'article_mention',
        source_page_key: 'article:other',
        source_revision: { kind: 'article', subject_key: 'article:other', revision_number: 1 },
        source_content_window_index: 0,
        target_page_key: page.entry.page_key,
        target_revision: { kind: 'article', subject_key: page.entry.page_key, revision_number: 2 },
        relationship_type: null,
        resolution: 'resolved',
        anchor_text: 'Company',
        context_excerpt: null,
        evidence_revision_id: null,
      },
    ],
    'incoming'
  );
  vi.mocked(adapter.fetchWikiCatalogLinks).mockResolvedValue(response);
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  await act(async () => result.current.loadLinks('incoming'));
  expect(result.current.state.status).toBe('stale');
  expect(result.current.state.document).toBeNull();
});

it('refuses a combined link batch beyond fifty windows and makes no link request', async () => {
  let index = 0;
  read.mockImplementation(async () =>
    readerFixture({ text: 'x', index, start: index, complete: index++ === 50 })
  );
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  for (let window = 1; window <= 50; window++) await act(async () => result.current.loadMore());
  expect(result.current.state.document?.windows).toHaveLength(51);
  act(() => result.current.loadLinks('graph'));
  expect(result.current.auxiliaryError).toContain('more than 50 loaded content windows');
  expect(adapter.fetchWikiCatalogLinks).not.toHaveBeenCalled();
  expect(result.current.state.document).not.toBeNull();
});

it('ignores continuation controls at collection EOF and preserves the selected history scope', async () => {
  const page = readerFixture();
  read.mockResolvedValue(page);
  vi.mocked(adapter.fetchWikiCatalogHistory).mockResolvedValue({
    scope: 'article',
    entries: [],
    pagination: { limit: 50, complete: true, next_cursor: null },
    read_state: collectionState('history'),
  });
  vi.mocked(adapter.fetchWikiCatalogLinks).mockResolvedValue(batchLinksFixture([page.read_state]));
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  await act(async () => result.current.loadHistory());
  await act(async () => result.current.loadLinks('outgoing'));
  act(() => {
    result.current.loadHistory(true);
    result.current.loadLinks('outgoing', true);
    result.current.loadMore();
  });
  expect(adapter.fetchWikiCatalogHistory).toHaveBeenCalledTimes(1);
  expect(adapter.fetchWikiCatalogLinks).toHaveBeenCalledTimes(1);
  expect(read).toHaveBeenCalledTimes(1);
});

it('refresh disposes only the previous outgoing projection and preserves original window bindings', async () => {
  const page = readerFixture();
  page.links.pagination = { limit: 50, complete: false, next_cursor: 'embedded-more' };
  page.links.truncated = true;
  const link: LinkPage['links'][number] = {
    origin: 'article_mention',
    source_page_key: page.entry.page_key,
    source_revision: page.displayed_revision,
    source_content_window_index: 0,
    target_page_key: 'article:target',
    target_revision: { kind: 'article', subject_key: 'article:target', revision_number: 2 },
    relationship_type: null,
    resolution: 'resolved',
    anchor_text: 'Target',
    context_excerpt: null,
    evidence_revision_id: null,
  };
  const refresh = deferred<LinkPage>();
  read.mockResolvedValue(page);
  vi.mocked(adapter.fetchWikiCatalogLinks)
    .mockResolvedValueOnce(batchLinksFixture([page.read_state], [link]))
    .mockReturnValueOnce(refresh.promise);
  const { result } = renderHook(() => useCompanyBrainReader('org:user'));
  await act(() => result.current.open(selector));
  await act(async () => result.current.loadLinks('outgoing'));
  expect(documentLinkPages(result.current.state.document)[0].links).toEqual([link]);
  expect(result.current.state.document?.windows[0]).toEqual({
    state: page.read_state,
    links: page.links,
    contentSummary: 'We help companies work together.',
  });
  act(() => result.current.loadLinks('outgoing'));
  expect(result.current.context).toBeNull();
  // The embedded outgoing window stays until a first outgoing read succeeds and replaces it.
  expect(result.current.linksOperation).toMatchObject({ phase: 'loading', direction: 'outgoing' });
  expect(documentLinkPages(result.current.state.document)[0].links).toEqual([link]);
  await act(async () => refresh.resolve(batchLinksFixture([page.read_state], [link])));
  expect(documentLinkPages(result.current.state.document)[0].links).toEqual([link]);
  expect(result.current.state.document?.windows[0].state).toEqual(page.read_state);
  expect(result.current.state.document?.outgoing?.pages).toHaveLength(1);
});

describe('Retry repeats the identical failed links request', () => {
  const down = () => new ApiClientError('Down', 500, {});
  /** A links call as sent, minus the per-call AbortSignal. */
  const sent = (call: unknown[]) => [call[0], { ...(call[1] as object), signal: undefined }];
  async function openPartial() {
    const first = readerFixture({ text: 'one', complete: false });
    const second = readerFixture({ text: 'two', start: 3, index: 1 });
    read.mockResolvedValueOnce(first).mockResolvedValueOnce(second);
    const hook = renderHook(() => useCompanyBrainReader('org:user'));
    await act(() => hook.result.current.open(selector));
    return { ...hook, first, second };
  }
  it.each(['incoming', 'outgoing', 'graph'] as const)(
    'a failed first %s read is retried with the same sources after the content grew',
    async direction => {
      const { result, first, second } = await openPartial();
      const fetch = vi.mocked(adapter.fetchWikiCatalogLinks);
      fetch.mockRejectedValueOnce(down()).mockRejectedValueOnce(down());
      await act(async () => result.current.loadLinks(direction));
      expect(result.current.linksOperation).toMatchObject({ phase: 'failed', attempt: 1 });
      await act(async () => result.current.loadMore());
      expect(result.current.state.document?.windows).toHaveLength(2);
      await act(async () => result.current.retryLinks());
      // Exactly the failed request: the first window only, not the grown [first, second].
      expect(fetch).toHaveBeenCalledTimes(2);
      expect(sent(fetch.mock.calls[1])).toEqual(sent(fetch.mock.calls[0]));
      expect(fetch.mock.calls[1][0]).toEqual([first.entry.page_key]);
      expect(fetch.mock.calls[1][1]).toMatchObject({
        sourceStates: [first.read_state],
        direction,
        depth: 1,
        cursor: undefined,
        expectedState: undefined,
      });
      // The same request failed twice in a row, so the count carries over.
      expect(result.current.linksOperation).toMatchObject({ phase: 'failed', attempt: 2 });
      fetch.mockResolvedValueOnce(batchLinksFixture([first.read_state], [], direction));
      await act(async () => result.current.retryLinks());
      expect(sent(fetch.mock.calls[2])).toEqual(sent(fetch.mock.calls[0]));
      expect(result.current.linksOperation).toEqual({ phase: 'idle' });
      expect(result.current.context?.latest.read_state).toMatchObject({
        kind: 'batch_links',
        sources: [expect.objectContaining({ content_window_index: 0 })],
      });
      // Both windows stay displayed; nothing of the grown document was sent or replaced.
      expect(result.current.state.document?.windows.map(window => window.state)).toEqual([
        first.read_state,
        second.read_state,
      ]);
    }
  );
  it('a fresh explicit load after the content grew is a new request over every window', async () => {
    const { result, first, second } = await openPartial();
    const fetch = vi.mocked(adapter.fetchWikiCatalogLinks);
    fetch.mockRejectedValueOnce(down());
    await act(async () => result.current.loadLinks('incoming'));
    await act(async () => result.current.loadMore());
    fetch.mockRejectedValueOnce(down());
    await act(async () => result.current.loadLinks('incoming'));
    expect(fetch.mock.calls[1][1]).toMatchObject({
      sourceStates: [first.read_state, second.read_state],
    });
    // A new request starts its own failure count.
    expect(result.current.linksOperation).toMatchObject({ phase: 'failed', attempt: 1 });
  });
  it('a failed continuation retries from its saved cursor and read state after the content grew', async () => {
    const { result, first } = await openPartial();
    const fetch = vi.mocked(adapter.fetchWikiCatalogLinks);
    const chain = batchLinksFixture([first.read_state], [], 'incoming', 'more');
    fetch
      .mockResolvedValueOnce(chain)
      .mockRejectedValueOnce(down())
      .mockResolvedValueOnce(batchLinksFixture([first.read_state], [], 'incoming'));
    await act(async () => result.current.loadLinks('incoming'));
    await act(async () => result.current.loadLinks('incoming', true));
    expect(result.current.linksOperation).toMatchObject({ phase: 'failed', step: 'continuation' });
    await act(async () => result.current.loadMore());
    await act(async () => result.current.retryLinks());
    expect(sent(fetch.mock.calls[2])).toEqual(sent(fetch.mock.calls[1]));
    expect(fetch.mock.calls[2][1]).toMatchObject({
      cursor: 'more',
      expectedState: chain.read_state,
      sourceStates: [first.read_state],
    });
    expect(result.current.linksOperation).toEqual({ phase: 'idle' });
  });
  it('reopening the page drops the failed request: Retry sends nothing for the old document', async () => {
    const { result, first } = await openPartial();
    const fetch = vi.mocked(adapter.fetchWikiCatalogLinks);
    fetch.mockRejectedValueOnce(down());
    await act(async () => result.current.loadLinks('incoming'));
    read.mockResolvedValueOnce(readerFixture({ text: 'fresh', complete: false }));
    await act(() => result.current.open(selector));
    expect(result.current.linksOperation).toEqual({ phase: 'idle' });
    await act(async () => result.current.retryLinks());
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(fetch.mock.calls[0][1]).toMatchObject({ sourceStates: [first.read_state] });
    expect(result.current.context).toBeNull();
  });
});

describe('formatAuthorityLabel', () => {
  it('replaces internal native_brain labels with plain-English Company Brain while preserving Recorded knowledge', () => {
    expect(formatAuthorityLabel('native_brain')).toBe('Company Brain');
    expect(formatAuthorityLabel('native brain')).toBe('Company Brain');
    expect(formatAuthorityLabel('Native Brain')).toBe('Company Brain');
    expect(formatAuthorityLabel('Recorded knowledge')).toBe('Recorded knowledge');
  });
});
