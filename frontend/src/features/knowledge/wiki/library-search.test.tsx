import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { CompanyBrainTree } from './CompanyBrainTree';
import { catalogFixture } from './companyBrainReaderFixtures';
import {
  LibrarySearchResults,
  MarkedSnippet,
  recordedLabel,
  searchedLabel,
  type LibrarySearchState,
} from './LibrarySearchResults';
import { librarySearchSchema, type LibrarySearch } from './wikiLibrarySearchContracts';

function answer(overrides: Partial<LibrarySearch> = {}): LibrarySearch {
  return librarySearchSchema.parse({
    query: 'supression',
    reading: { terms: ['supression'], corrected: [['supression', 'suppress']], related: [] },
    results: [
      {
        page_key: 'brain:suppress',
        title: 'Suppress customers, never reassign',
        kind: 'native',
        type_label: 'Play',
        quality: 'close',
        matched: ['title'],
        snippet: 'When a rep request names a current customer, suppress the contact from outreach.',
        highlights: [[45, 53]],
        owner: 'Binah (agent)',
        recorded_at: '2026-10-30',
      },
      {
        page_key: 'brain:dnc',
        title: 'Do not contact current Acme customers',
        kind: 'native',
        type_label: 'Fact',
        quality: 'close',
        matched: ['claim'],
        snippet: null,
        highlights: [],
        owner: null,
        recorded_at: null,
      },
    ],
    total_matches: 2,
    searched: {
      native_pages: 84,
      entity_pages: 1220,
      entity_pages_unread: 0,
      other_pages: 0,
      coverage: 'known',
      complete: true,
    },
    elapsed_ms: 70,
    ...overrides,
  });
}

const done = (result: LibrarySearch, q = result.query): LibrarySearchState => ({
  q,
  status: 'done',
  result,
});

describe('whole-library search results', () => {
  it('shows the best pages with the matched words marked, their owner and when they were recorded', () => {
    render(
      <LibrarySearchResults state={done(answer())} typed="supression" onOpen={() => undefined} />
    );
    const results = screen.getByRole('region', { name: 'Search results' });
    expect(within(results).getByRole('status')).toHaveTextContent('2 pages match');
    const first = within(results).getByRole('button', {
      name: /Suppress customers, never reassign/,
    });
    expect(first).toHaveTextContent('Owner: Binah (agent)');
    expect(first).toHaveTextContent('Recorded 30 Oct 2026');
    expect(within(first).getByText('suppress', { selector: 'mark' })).toBeVisible();
    // A page with no sentence to show is still a result, with its name and kind.
    expect(
      within(results).getByRole('button', { name: /Do not contact current Acme customers/ })
    ).toHaveTextContent('Fact');
  });

  it('says how a misspelling was read instead of silently correcting it', () => {
    render(
      <LibrarySearchResults state={done(answer())} typed="supression" onOpen={() => undefined} />
    );
    expect(screen.getByText('Read as: supression → suppress')).toBeVisible();
  });

  it('names the related words it also looked for', () => {
    const related = answer({
      query: 'never contact existing customers',
      reading: {
        terms: ['never', 'contact', 'existing', 'customers'],
        corrected: [],
        related: ['suppress', 'exclude'],
      },
    });
    render(
      <LibrarySearchResults
        state={done(related)}
        typed="never contact existing customers"
        onOpen={() => undefined}
      />
    );
    expect(screen.getByText('Also looked for: suppress, exclude')).toBeVisible();
  });

  it('opens the page a result names, in a new tab for a modified click', () => {
    const onOpen = vi.fn();
    render(<LibrarySearchResults state={done(answer())} typed="supression" onOpen={onOpen} />);
    fireEvent.click(screen.getByRole('button', { name: /Suppress customers, never reassign/ }));
    expect(onOpen).toHaveBeenLastCalledWith(
      { kind: 'page', pageKey: 'brain:suppress', revision: null, focusClaim: null },
      false
    );
    fireEvent.click(screen.getByRole('button', { name: /Do not contact current/ }), {
      metaKey: true,
    });
    expect(onOpen).toHaveBeenLastCalledWith(
      { kind: 'page', pageKey: 'brain:dnc', revision: null, focusClaim: null },
      true
    );
  });

  it('is honest when nothing matches: how much was looked through, and a way forward', () => {
    const none = answer({
      query: 'qwxzv nonsense',
      reading: { terms: ['qwxzv', 'nonsense'], corrected: [], related: [] },
      results: [],
      total_matches: 0,
    });
    render(
      <LibrarySearchResults state={done(none)} typed="qwxzv nonsense" onOpen={() => undefined} />
    );
    expect(screen.getByRole('status')).toHaveTextContent(
      'Nothing in the Brain matches “qwxzv nonsense”. I looked through 1,304 pages, including close spellings and related words. Try fewer or different words, or ask Binah.'
    );
    expect(screen.queryByText(/No matches in this window/)).toBeNull();
    expect(screen.queryByRole('button', { name: /Continue/ })).toBeNull();
  });

  it('says so when part of a very large library was not read, and never claims nothing matches', () => {
    const partial = answer({
      results: [],
      total_matches: 0,
      searched: {
        native_pages: 84,
        entity_pages: 4000,
        entity_pages_unread: 900,
        other_pages: 0,
        coverage: 'known',
        complete: false,
      },
    });
    render(
      <LibrarySearchResults state={done(partial)} typed="supression" onOpen={() => undefined} />
    );
    expect(screen.getByRole('status')).toHaveTextContent(
      'The whole-library search could not cover everything, so it cannot say “supression” matches nothing. 900 pages could not be read, so more may match.'
    );
    expect(screen.queryByText(/Nothing in the Brain matches/)).toBeNull();
  });

  it('never calls an incomplete search complete when the server named no unread page', () => {
    const partial = answer({
      results: [],
      total_matches: 0,
      searched: {
        native_pages: 84,
        entity_pages: 4000,
        entity_pages_unread: 0,
        other_pages: 0,
        coverage: 'known',
        complete: false,
      },
    });
    expect(searchedLabel(partial, false)).toBe(
      '4,084 pages in the library. The search did not cover the whole library; more may match.'
    );
    // A two-letter question is answered incomplete by design; it must not claim a miss.
    render(
      <LibrarySearchResults
        state={{ ...done(partial), q: 'pr' }}
        typed="pr"
        onOpen={() => undefined}
      />
    );
    expect(screen.getByRole('status')).toHaveTextContent(
      'The whole-library search could not cover everything, so it cannot say “pr” matches nothing.'
    );
  });

  it('keeps the last answer on screen, dimmed, while the next one is read', () => {
    render(
      <LibrarySearchResults
        state={{ q: 'supression', status: 'loading', result: answer() }}
        typed="supressio"
        onOpen={() => undefined}
      />
    );
    const results = screen.getByRole('region', { name: 'Search results' });
    expect(results).toHaveAttribute('aria-busy', 'true');
    expect(results).toHaveAttribute('data-pending', 'true');
    expect(within(results).getByRole('status')).toHaveTextContent('Searching the whole library…');
    expect(within(results).getByRole('button', { name: /Suppress customers/ })).toBeVisible();
  });

  it('says it is searching on the first read and tells a failed read apart from an empty one', () => {
    const { rerender } = render(
      <LibrarySearchResults
        state={{ q: 'a', status: 'loading', result: null }}
        typed="a"
        onOpen={() => undefined}
      />
    );
    expect(screen.getByRole('status')).toHaveTextContent('Searching the whole library…');
    rerender(
      <LibrarySearchResults
        state={{ q: 'a', status: 'error', result: null }}
        typed="a"
        onOpen={() => undefined}
      />
    );
    expect(screen.getByRole('status')).toHaveTextContent('could not finish just now');
    expect(screen.queryByText(/Nothing in the Brain matches/)).toBeNull();
  });
});

describe('snippet marks and dates', () => {
  it('ignores marks that do not fit the text and keeps the text whole', () => {
    const { container } = render(
      <MarkedSnippet
        text="Suppress the contact"
        highlights={[
          [0, 8],
          [4, 6],
          [50, 60],
          [-1, 3],
        ]}
      />
    );
    expect(container.textContent).toBe('Suppress the contact');
    expect(container.querySelectorAll('mark')).toHaveLength(1);
  });

  it('reads a date the way the rest of the product does and shows anything else as given', () => {
    expect(recordedLabel('2026-10-30')).toBe('30 Oct 2026');
    expect(recordedLabel(null)).toBeNull();
    expect(recordedLabel('last week')).toBe('last week');
  });
});

describe('the library tree during a search', () => {
  function renderTree(librarySearch: LibrarySearchState | null, search = 'supression') {
    const onOpen = vi.fn();
    render(
      <CompanyBrainTree
        catalog={{
          ...catalogFixture([], false),
          entries: [],
        }}
        query={{ q: search }}
        search={search}
        onSearch={() => undefined}
        collapsed={[]}
        onCollapsed={() => undefined}
        onContinueFacets={() => undefined}
        busy={false}
        error=""
        onQuery={() => undefined}
        onContinue={() => undefined}
        onOpen={onOpen}
        onClose={() => undefined}
        librarySearch={librarySearch}
      />
    );
    return onOpen;
  }

  it('answers from the whole library instead of "No matches in this window"', () => {
    const onOpen = renderTree(done(answer()));
    expect(screen.queryByText(/No matches in this window/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Continue search' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /Suppress customers, never reassign/ }));
    expect(onOpen).toHaveBeenCalledWith(
      { kind: 'page', pageKey: 'brain:suppress', revision: null, focusClaim: null },
      false
    );
  });

  it('keeps search failure visible when the search cannot run', () => {
    renderTree({ q: 'supression', status: 'error', result: null });
    expect(screen.getByText(/whole-library search could not finish/)).toBeVisible();
    expect(screen.queryByText(/No matches in this window/)).toBeNull();
  });

  it('states in the footer how much of the library the search looked through', () => {
    renderTree(done(answer()));
    expect(screen.getByText('Searched all 1,304 pages')).toBeVisible();
    expect(screen.queryByText(/Loading the library/)).toBeNull();
  });

  it('drops "all" from the footer when the search did not cover the whole library', () => {
    renderTree(
      done(
        answer({
          searched: {
            native_pages: 84,
            entity_pages: 1220,
            entity_pages_unread: 12,
            other_pages: 0,
            coverage: 'known',
            complete: false,
          },
        })
      )
    );
    expect(
      screen.getByText('1,304 pages in the library. 12 pages could not be read, so more may match.')
    ).toBeVisible();
    expect(screen.queryByText(/Searched all/)).toBeNull();
  });

  it('distinguishes the library size from an incomplete search with no unread pages', () => {
    renderTree(done(answer({ searched: {
      native_pages: 139, entity_pages: 0, other_pages: 0,
      entity_pages_unread: 0, coverage: 'known', complete: false,
    } })));
    expect(screen.getByText('139 pages in the library. The search did not cover the whole library; more may match.')).toBeVisible();
    expect(screen.queryByText(/Searched 139 pages/)).toBeNull();
  });

  it('shows the library as before when nothing is typed', () => {
    renderTree(null, '');
    expect(screen.queryByRole('region', { name: 'Search results' })).toBeNull();
  });

  it('states the search in the footer while it reads, instead of the list count', () => {
    renderTree({ q: 'supression', status: 'loading', result: null });
    const footer = document.querySelector('.company-brain-tree-footer');
    expect(footer).toHaveTextContent('Searching the whole library…');
    expect(footer).not.toHaveTextContent('authorized page');
  });

  it('accepts a null population and says the coverage is unknown instead of printing a zero', () => {
    // A cancelled count answers three nulls and coverage "unknown"; the strict schema must accept
    // it and every render site must say so, because null plus zero arithmetic would have printed
    // "Searched all 84 pages" — a confident number for a library nobody counted.
    const unknown = answer({
      searched: {
        native_pages: null,
        entity_pages: null,
        entity_pages_unread: 0,
        other_pages: null,
        coverage: 'unknown',
        complete: true,
      },
    });
    expect(unknown.searched.coverage).toBe('unknown');
    expect(searchedLabel(unknown, false)).toBe(
      'Searched the whole library; the page count is unavailable right now.'
    );
    render(
      <LibrarySearchResults state={done(unknown)} typed="supression" onOpen={() => undefined} />
    );
    expect(screen.getByRole('status')).not.toHaveTextContent(/0 pages/);
  });

  it('keeps the whole total unknown when only one population is missing', () => {
    // The counts are one statement of fact: summing the two that arrived would understate the
    // library and read as a measurement.
    const partial = answer({
      searched: {
        native_pages: 84,
        entity_pages: null,
        entity_pages_unread: 0,
        other_pages: 0,
        coverage: 'unknown',
        complete: true,
      },
    });
    expect(searchedLabel(partial, false)).toContain('page count is unavailable right now');
    expect(searchedLabel(partial, false)).not.toContain('84');
  });

  it('says the coverage is unknown in an empty answer instead of claiming a page count', () => {
    const unknown = answer({
      query: 'zzzzqq',
      results: [],
      total_matches: 0,
      searched: {
        native_pages: null,
        entity_pages: null,
        entity_pages_unread: 0,
        other_pages: null,
        coverage: 'unknown',
        complete: true,
      },
    });
    render(<LibrarySearchResults state={done(unknown)} typed="zzzzqq" onOpen={() => undefined} />);
    const empty = screen.getByRole('status');
    expect(empty).toHaveTextContent('Nothing in the Brain matches “zzzzqq”');
    expect(empty).toHaveTextContent('coverage is unknown');
    expect(empty).not.toHaveTextContent(/0 pages/);
  });

  it('still requires the coverage label and every population on the wire', () => {
    // A missing field is a protocol error, not a silent "known": the strict schema refuses it.
    expect(() =>
      librarySearchSchema.parse({
        query: 'x',
        reading: { terms: ['x'], corrected: [], related: [] },
        results: [],
        total_matches: 0,
        searched: { native_pages: 1, entity_pages: 1, entity_pages_unread: 0, complete: true },
        elapsed_ms: 1,
      })
    ).toThrow();
  });

  it('says the search did not finish in the footer rather than stating a library count', () => {
    renderTree({ q: 'supression', status: 'error', result: null });
    const footer = document.querySelector('.company-brain-tree-footer');
    expect(footer).toHaveTextContent('The search did not finish.');
    expect(footer).not.toHaveTextContent('authorized page');
  });
});
