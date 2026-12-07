import { render, screen, fireEvent, act, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { KnowledgePage } from '../KnowledgeWorkspace';
import {
  FIXTURE_ID,
  catalogFixture,
  collectionState,
  libraryGraphFixture,
  readerFixture,
  readerHarness,
} from './companyBrainReaderFixtures';
import {
  catalogPageSchema,
  recentChangePageSchema,
  type CatalogPage,
  type RecentChangePage,
} from './wikiCatalogContracts';
import * as wikiCatalogAdapter from './wikiCatalogAdapter';
import { measuredCounts } from './WikiPanel';

/**
 * A collection read that accepts the socket and then never answers.
 *
 * The staging walk observed exactly this shape on `/knowledge`:
 * the served bundle issued the catalog read, but no response ever arrived, and
 * the rail stayed on "Loading library" indefinitely. The capture method only
 * recorded responses, so the walk read the non-answer as "no request"; the
 * code proves the read is issued (catalogBusy is set before the fetch), so the
 * observable defect is the un-resolved loading state.
 */
function neverSettles(_query: unknown, options?: { signal?: AbortSignal }): Promise<never> {
  return new Promise((_resolve, reject) => {
    const abort = () => reject(new DOMException('Aborted', 'AbortError'));
    if (options?.signal?.aborted) abort();
    else options?.signal?.addEventListener('abort', abort, { once: true });
  });
}

/** `fetchWikiCatalogChanges` takes its options object as the first argument. */
function neverSettlesChanges(options?: { signal?: AbortSignal }): Promise<never> {
  return neverSettles(null, options);
}

type ReadOptions = { signal?: AbortSignal };

/**
 * A read that answers after `ms` and honours its abort the way the transport does: an
 * aborted request rejects and cannot deliver a late answer into a read the client gave up.
 */
function answersAfter<T>(ms: number, value: T) {
  return (options?: ReadOptions): Promise<T> =>
    new Promise((resolve, reject) => {
      const timer = setTimeout(() => resolve(value), ms);
      options?.signal?.addEventListener(
        'abort',
        () => {
          clearTimeout(timer);
          reject(new DOMException('Aborted', 'AbortError'));
        },
        { once: true }
      );
    });
}

function changesFixture(): RecentChangePage {
  return recentChangePageSchema.parse({
    schema_version: 'company_brain_catalog.v2',
    entries: [],
    pagination: { limit: 50, next_cursor: null, complete: true },
    scan: {
      scanned_events: 0,
      authorized_events: 0,
      ledger_exhausted: true,
      stop: 'ledger_exhausted',
    },
    read_state: collectionState('changes'),
    receipt: { receipt_id: FIXTURE_ID, request_id: 'changes-request' },
  });
}

/** The library rail's footer: the count once loaded, or the loading progress while it reads. */
function libraryFooter() {
  return within(screen.getByRole('complementary', { name: 'Pages' })).getByRole('status');
}

describe('Company Brain collection reads are bounded', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('starts one graph chain only after the initial catalog read succeeds', async () => {
    const page = readerFixture();
    let release: (value: ReturnType<typeof catalogFixture>) => void = () => {
      throw new Error('Catalog request has not started');
    };
    const catalog = vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockImplementation(
      () =>
        new Promise(resolve => {
          release = resolve;
        })
    );
    const graph = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiLibraryGraph')
      .mockResolvedValue(libraryGraphFixture([page.entry]));
    render(<KnowledgePage />, readerHarness());

    expect(catalog).toHaveBeenCalledTimes(1);
    expect(graph).not.toHaveBeenCalled();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_001);
    });
    expect(graph).not.toHaveBeenCalled();
    await act(async () => {
      release(catalogFixture([page.entry]));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000);
    });
    expect(graph).toHaveBeenCalledTimes(1);
    expect(graph.mock.calls[0][0]?.signal?.aborted).toBe(false);
    expect(catalog.mock.calls[0][1]?.signal?.aborted).toBe(false);
    expect(screen.queryByText(/Loading took too long/)).toBeNull();
  });

  it('does not start a graph for a tab left before the catalog settles', async () => {
    let release: (value: ReturnType<typeof catalogFixture>) => void = () => {
      throw new Error('Catalog request has not started');
    };
    const catalog = vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockImplementation(
      () =>
        new Promise(resolve => {
          release = resolve;
        })
    );
    const graph = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiLibraryGraph')
      .mockResolvedValue(libraryGraphFixture([readerFixture().entry]));
    render(<KnowledgePage />, readerHarness());
    fireEvent.click(screen.getByRole('button', { name: 'Brain index' }));
    await act(async () => {
      release(catalogFixture([readerFixture().entry]));
    });
    expect(catalog).toHaveBeenCalledTimes(1);
    expect(graph).not.toHaveBeenCalled();
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Graph view' }));
    });
    expect(graph).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Brain index' }));
    fireEvent.click(screen.getByRole('button', { name: 'Graph view' }));
    expect(graph).toHaveBeenCalledTimes(1);
  });

  it('resolves the library rail out of "Loading library" when the catalog read never answers', async () => {
    const spy = vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockImplementation(neverSettles);
    const graph = vi.spyOn(wikiCatalogAdapter, 'fetchWikiLibraryGraph');
    const harness = readerHarness('/knowledge?reader=graph');
    render(<KnowledgePage />, { wrapper: harness.wrapper });

    // The read was issued and the rail shows its progress from the first second.
    expect(spy).toHaveBeenCalled();
    expect(libraryFooter()).toHaveTextContent('Loading the library... 0 s');

    await act(async () => {
      await vi.advanceTimersByTimeAsync(24_000);
    });

    // Still inside the deadline: a slow server is waited for, not abandoned.
    expect(libraryFooter()).toHaveTextContent('Loading the library... 24 s');
    expect(screen.queryByText(/did not answer in time/)).toBeNull();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });

    // A non-answer is not a success: the rail leaves loading and names its control.
    const sidebar = screen.getByRole('complementary', { name: 'Pages' });
    expect(within(sidebar).queryByText(/Loading the library/)).toBeNull();
    expect(within(sidebar).getByRole('alert')).toHaveClass('company-brain-error');
    expect(
      within(sidebar).getByText(/The library did not answer in time\. Nothing changed\./)
    ).toBeInTheDocument();
    expect(within(sidebar).getByRole('button', { name: 'Reload library' })).toBeInTheDocument();
    // The graph beside it reports the same state instead of "Loading the graph" forever.
    expect(screen.queryByText('Loading the graph')).toBeNull();
    expect(screen.getAllByText(/The library did not answer in time\./)).toHaveLength(2);
    expect(graph).not.toHaveBeenCalled();

    spy.mockResolvedValueOnce(catalogFixture([readerFixture().entry]));
    graph.mockResolvedValueOnce(libraryGraphFixture([readerFixture().entry]));
    await act(async () => {
      fireEvent.click(within(sidebar).getByRole('button', { name: 'Reload library' }));
    });
    // Reload is a new read on a new signal; the timed-out one stays aborted.
    expect(spy).toHaveBeenCalledTimes(2);
    expect(spy.mock.calls[0][1]?.signal?.aborted).toBe(true);
    expect(spy.mock.calls[1][1]?.signal?.aborted).toBe(false);
    expect(graph).toHaveBeenCalledTimes(1);
    // The Reload control unmounted with its read; focus lands on the rail's status line.
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toHaveTextContent('1 authorized page');
  });

  it('keeps a read the server is still completing at its measured worst case', async () => {
    // Staging measured the catalog answering at 16.2 s: its 13 s bound plus 3.2 s overhead.
    const page = readerFixture();
    const spy = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiCatalog')
      .mockImplementation((_query, options) =>
        answersAfter(16_500, catalogFixture([page.entry]))(options)
      );
    render(<KnowledgePage />, readerHarness());

    await act(async () => {
      await vi.advanceTimersByTimeAsync(16_500);
    });

    expect(screen.queryByText(/did not answer in time/)).toBeNull();
    expect(screen.getAllByText(page.entry.title)).not.toHaveLength(0);
    expect(spy.mock.calls[0][1]?.signal?.aborted).toBe(false);
  });

  it('resolves a stalled recent-changes read with its elapsed wait and a Try again that re-requests it', async () => {
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockResolvedValue(
      catalogFixture([readerFixture().entry])
    );
    const changes = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiCatalogChanges')
      .mockImplementation(neverSettlesChanges);
    const harness = readerHarness('/knowledge?reader=recent');
    render(<KnowledgePage />, { wrapper: harness.wrapper });

    fireEvent.click(screen.getByRole('button', { name: 'Load recent changes' }));
    expect(changes).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(12_000);
    });
    expect(screen.getByText(/^Loading recent changes\.\.\./)).toHaveTextContent(
      'Loading recent changes... 12 s'
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(13_000);
    });

    const alert = screen.getByRole('alert');
    expect(alert).toHaveClass('company-brain-error');
    expect(alert).toHaveTextContent(
      'Recent changes did not answer in time. Nothing changed. Try again.'
    );
    expect(screen.queryByText(/Start a fresh read/)).toBeNull();

    changes.mockResolvedValueOnce(changesFixture());
    await act(async () => {
      fireEvent.click(within(alert).getByRole('button', { name: 'Try again' }));
    });
    expect(changes).toHaveBeenCalledTimes(2);
    expect(changes.mock.calls[1][0]?.signal?.aborted).toBe(false);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('No recorded changes.')).toBeInTheDocument();
    // The Try again control unmounted with its alert; focus lands on the section
    // heading, which is a section under the page's one h1, not a page heading.
    expect(document.activeElement?.tagName).toBe('H2');
    expect(document.activeElement).toHaveTextContent('Recent changes');
  });
});

describe('Company Brain index names a control the reader can use', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('loads the next catalog page from the index while the library is partial', async () => {
    const first = readerFixture({ pageKey: 'article:first', title: 'First page' });
    const second = readerFixture({ pageKey: 'article:second', title: 'Second page' });
    const catalog = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiCatalog')
      .mockResolvedValueOnce(catalogFixture([first.entry], false))
      .mockResolvedValueOnce(catalogFixture([second.entry]));
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(screen.getAllByText('First page')).not.toHaveLength(0);
    expect(screen.getByText(/The index is partial/)).toBeInTheDocument();

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Load more index pages' }));
    });

    expect(catalog).toHaveBeenCalledTimes(2);
    expect(catalog.mock.calls[1][1]?.cursor).toBe('next-catalog');
    expect(screen.getAllByText('Second page')).not.toHaveLength(0);
    expect(screen.queryByRole('button', { name: 'Load more index pages' })).toBeNull();
    expect(screen.queryByText(/The index is partial/)).toBeNull();
    // The load-more control unmounted on the last page; focus lands on the index status line.
    expect(document.activeElement).not.toBe(document.body);
    expect(document.activeElement).toHaveTextContent(
      'These are the authorized results for the current library search.'
    );
  });

  it('says the index is empty and names Reload library when the library did not load', async () => {
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockImplementation(neverSettles);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_000);
    });

    expect(screen.queryByText(/The index is partial/)).toBeNull();
    expect(
      screen.getByText(
        'The library did not load, so the index is empty. Use Reload library in the left pane to try again.'
      )
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Reload library' })).toBeInTheDocument();
  });
});

describe('Company Brain index states a recent-window read', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  const answerBound = {
    bound_seconds: 13,
    elapsed_seconds: 12.5,
    overhead_seconds: 0.4,
    closing_check: 'verified',
    entries_stop: 'recent_window_exhausted',
  };

  it('parses a recent window and says the index holds only the most recent pages', async () => {
    const first = readerFixture({ pageKey: 'article:first', title: 'First page' });
    const page = catalogPageSchema.parse({
      ...catalogFixture([first.entry], false),
      answer_bound: {
        ...answerBound,
        recent_window: { revisions_considered: 50, older_revisions_not_loaded: true },
      },
    });
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockResolvedValue(page);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(page.answer_bound?.recent_window?.revisions_considered).toBe(50);
    expect(
      screen.getByText('Showing the 50 most recent pages. Older pages are not loaded yet.')
    ).toBeInTheDocument();
    expect(screen.queryByText(/The index is partial/)).toBeNull();
  });

  it('parses an answer bound without a recent window and states no recent-window line', async () => {
    const first = readerFixture({ pageKey: 'article:first', title: 'First page' });
    const page = catalogPageSchema.parse({
      ...catalogFixture([first.entry], false),
      answer_bound: answerBound,
    });
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockResolvedValue(page);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(page.answer_bound?.recent_window).toBeUndefined();
    expect(screen.queryByText(/Showing the/)).toBeNull();
    expect(screen.getByText(/The index is partial/)).toBeInTheDocument();
  });
});

describe('Company Brain counts never claim an exact total from a windowed read', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  /** A complete scan of the most recent window: complete, but not the whole library. */
  function windowedCompletePage(): CatalogPage {
    return catalogPageSchema.parse({
      ...catalogFixture([readerFixture().entry]),
      counts: { library_pages: null, counts_complete: false, by_authority: [] },
      answer_bound: {
        bound_seconds: 13,
        elapsed_seconds: 12.5,
        overhead_seconds: 0.4,
        closing_check: 'verified',
        entries_stop: 'recent_window_exhausted',
        recent_window: { revisions_considered: 50, older_revisions_not_loaded: true },
      },
    });
  }

  it('keeps a windowed complete page uncounted instead of measuring its window as the library', () => {
    const counts = measuredCounts(windowedCompletePage());

    expect(counts.counts_complete).toBe(false);
    expect(counts.library_pages).toBeNull();
  });

  it('still measures the count of an unwindowed complete page', () => {
    const page: CatalogPage = {
      ...catalogFixture([readerFixture().entry]),
      counts: { library_pages: null, counts_complete: false, by_authority: [] },
    };

    const counts = measuredCounts(page);

    expect(counts.counts_complete).toBe(true);
    expect(counts.library_pages).toBe(1);
  });

  it('labels the rail footer of a windowed complete page as loaded so far, not as the library', async () => {
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockResolvedValue(windowedCompletePage());
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(libraryFooter()).toHaveTextContent('1 authorized page loaded so far');
  });

  it('still states the exact count when the server serializes recent_window as null', async () => {
    const first = readerFixture({ pageKey: 'article:first', title: 'First page' });
    const page = catalogPageSchema.parse({
      ...catalogFixture([first.entry]),
      answer_bound: {
        bound_seconds: 13,
        elapsed_seconds: 4.2,
        overhead_seconds: 0.1,
        closing_check: 'verified',
        entries_stop: 'library_exhausted',
        recent_window: null,
      },
    });
    expect(page.answer_bound?.recent_window).toBeNull();
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockResolvedValue(page);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(libraryFooter()).toHaveTextContent('1 authorized page');
    expect(libraryFooter()).not.toHaveTextContent('loaded so far');
  });
});

/** A read the test settles by hand, so the reader can act while it is still pending. */
function deferred<T>() {
  let resolve: (value: T) => void = () => undefined;
  const promise = new Promise<T>(settle => {
    resolve = settle;
  });
  return { promise, resolve };
}

describe('Company Brain focus stays where the reader moved it', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('keeps focus on the rail search when a load-more read ends after the reader moved to it', async () => {
    const first = readerFixture({ pageKey: 'article:first', title: 'First page' });
    const second = readerFixture({ pageKey: 'article:second', title: 'Second page' });
    const next = deferred<CatalogPage>();
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog')
      .mockResolvedValueOnce(catalogFixture([first.entry], false))
      .mockReturnValueOnce(next.promise);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    fireEvent.click(screen.getByRole('button', { name: 'Load more index pages' }));
    const search = screen.getByLabelText('Search the whole library');
    search.focus();

    await act(async () => {
      next.resolve(catalogFixture([second.entry]));
    });

    expect(document.activeElement).toBe(search);
  });

  it('keeps focus on the rail search when a Try again read ends after the reader moved to it', async () => {
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog').mockResolvedValue(
      catalogFixture([readerFixture().entry])
    );
    const next = deferred<RecentChangePage>();
    const changes = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiCatalogChanges')
      .mockImplementationOnce(neverSettlesChanges)
      .mockReturnValueOnce(next.promise);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=recent'));
    fireEvent.click(screen.getByRole('button', { name: 'Load recent changes' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_000);
    });
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    const search = screen.getByLabelText('Search the whole library');
    search.focus();

    await act(async () => {
      next.resolve(changesFixture());
    });

    expect(changes).toHaveBeenCalledTimes(2);
    expect(document.activeElement).toBe(search);
  });

  it('keeps focus on the rail search when a Reload library read ends after the reader moved to it', async () => {
    const next = deferred<CatalogPage>();
    const catalog = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiCatalog')
      .mockImplementationOnce(neverSettles)
      .mockReturnValueOnce(next.promise);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_000);
    });
    fireEvent.click(screen.getByRole('button', { name: 'Reload library' }));
    const search = screen.getByLabelText('Search the whole library');
    search.focus();

    await act(async () => {
      next.resolve(catalogFixture([readerFixture().entry]));
    });

    expect(catalog).toHaveBeenCalledTimes(2);
    expect(document.activeElement).toBe(search);
  });

  it('names the failure on the index status line that takes focus when a load-more read does not answer', async () => {
    const first = readerFixture({ pageKey: 'article:first', title: 'First page' });
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiCatalog')
      .mockResolvedValueOnce(catalogFixture([first.entry], false))
      .mockImplementationOnce(neverSettles);
    render(<KnowledgePage />, readerHarness('/knowledge?reader=index'));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    fireEvent.click(screen.getByRole('button', { name: 'Load more index pages' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(25_000);
    });

    expect(document.activeElement).toHaveTextContent(
      'The library did not answer in time. Nothing changed.'
    );
  });
});

describe('Company Brain opens on a settled session whose profile carries no user id', () => {
  afterEach(() => vi.restoreAllMocks());

  it('still issues and renders the catalog read instead of stalling on the access state', async () => {
    const harness = readerHarness();
    // `/auth/profiles/me/` can be absent while entitlements authorize the read;
    // `fetchSessionIdentity` degrades that to `userId: null`.
    harness.client.setQueryData(['session-identity'], {
      displayName: null,
      fullName: null,
      initials: null,
      avatarUrl: null,
      organizationName: null,
      userId: null,
    });
    const catalogSpy = vi
      .spyOn(wikiCatalogAdapter, 'fetchWikiCatalog')
      .mockResolvedValue(catalogFixture([readerFixture().entry]));

    render(<KnowledgePage />, { wrapper: harness.wrapper });

    expect(await screen.findAllByText('Company overview')).not.toHaveLength(0);
    expect(catalogSpy).toHaveBeenCalled();
  });
});
