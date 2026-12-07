import { Fragment } from 'react';
import { Button } from '@/design-system';
import type { ReaderDestination } from './companyBrainReaderState';
import type { LibraryHit, LibrarySearch } from './wikiLibrarySearchContracts';

/** What the panel holds for the search box: the text searched, how the read is going, the answer. */
export type LibrarySearchState = {
  q: string;
  status: 'loading' | 'done' | 'error';
  result: LibrarySearch | null;
};

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

/** "2026-10-30" as "30 Oct 2026"; anything else is shown as given. */
export function recordedLabel(iso: string | null): string | null {
  if (!iso) return null;
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  const month = match ? MONTHS[Number(match[2]) - 1] : undefined;
  return match && month ? `${Number(match[3])} ${month} ${match[1]}` : iso;
}

/** The snippet with the matched words marked; offsets that do not fit are ignored. */
export function MarkedSnippet({
  text,
  highlights,
}: {
  text: string;
  highlights: [number, number][];
}) {
  const spans = [...highlights]
    .filter(([start, end]) => start >= 0 && end > start && end <= text.length)
    .sort((a, b) => a[0] - b[0]);
  const parts: { text: string; mark: boolean }[] = [];
  let cursor = 0;
  for (const [start, end] of spans) {
    if (start < cursor) continue;
    if (start > cursor) parts.push({ text: text.slice(cursor, start), mark: false });
    parts.push({ text: text.slice(start, end), mark: true });
    cursor = end;
  }
  if (cursor < text.length) parts.push({ text: text.slice(cursor), mark: false });
  return (
    <>
      {parts.map((part, index) =>
        part.mark ? (
          <mark key={index}>{part.text}</mark>
        ) : (
          <Fragment key={index}>{part.text}</Fragment>
        )
      )}
    </>
  );
}

/**
 * The pages the read looked through, from the server's own coverage counts. They are the
 * indexed populations the answer was drawn from, so they are stated together — and a population
 * that could not be counted makes the whole total unknown, never a smaller number: summing the
 * counts that did arrive would print a confident figure for a library nobody measured.
 */
function lookedThrough(result: LibrarySearch): number | null {
  const { native_pages: native, entity_pages: entity, other_pages: other } = result.searched;
  if (native === null || entity === null || other === null) return null;
  return native + entity + other;
}

/** What the rail says when the server could not count the library it searched. */
const COVERAGE_UNKNOWN_FOOTER = 'the page count is unavailable right now';
const COVERAGE_UNKNOWN_EMPTY = 'The library could not be counted just now, so coverage is unknown.';

/**
 * What an incomplete read can honestly add. It names the pages verification could not read
 * when the server counted any; otherwise it says only that the search did not cover the whole
 * library. The wire carries no reason for an incomplete answer, so this never invents one.
 */
function notCovered(result: LibrarySearch): string | null {
  if (result.searched.complete) return null;
  const unread = result.searched.entity_pages_unread;
  return unread
    ? `${unread.toLocaleString()} ${unread === 1 ? 'page' : 'pages'} could not be read, so more may match.`
    : 'The search did not cover the whole library; more may match.';
}

/** What the footer says while a search is showing: how much of the library it looked through. */
export function searchedLabel(result: LibrarySearch, pending: boolean): string {
  if (pending) return 'Searching the whole library…';
  const looked = lookedThrough(result);
  if (looked === null) {
    return result.searched.complete
      ? `Searched the whole library; ${COVERAGE_UNKNOWN_FOOTER}.`
      : `Searched the library; ${COVERAGE_UNKNOWN_FOOTER}. ${notCovered(result)}`;
  }
  const counted = looked.toLocaleString();
  if (result.searched.complete) return `Searched all ${counted} pages`;
  return `${counted} pages in the library. ${notCovered(result)}`;
}

function hitMeta(hit: LibraryHit): string {
  return [
    hit.type_label,
    hit.owner ? `Owner: ${hit.owner}` : null,
    recordedLabel(hit.recorded_at) ? `Recorded ${recordedLabel(hit.recorded_at)}` : null,
  ]
    .filter(Boolean)
    .join(' · ');
}

/**
 * The library searched whole: best matches first, each with the sentence that matched, who
 * owns it and when it was recorded. A misspelling that was repaired and the library's own
 * related words are stated, and an empty answer says how much was looked through.
 */
export function LibrarySearchResults({
  state,
  typed,
  selectedKey,
  onOpen,
}: {
  state: LibrarySearchState;
  /** The text now in the search box; differs from `state.q` while a new read is under way. */
  typed: string;
  selectedKey?: string;
  onOpen: (destination: ReaderDestination, newTab?: boolean) => void;
}) {
  const { result } = state;
  const pending = state.status === 'loading' || state.q !== typed.trim();
  if (state.status === 'error' && !result) {
    return (
      <p className="company-brain-tree-empty rb-type-body-sm" role="status">
        The whole-library search could not finish just now. Nothing was changed. Try the search
        again, or clear the search box to browse the library.
      </p>
    );
  }
  if (!result) {
    return (
      <p className="company-brain-tree-empty rb-type-body-sm" role="status">
        Searching the whole library…
      </p>
    );
  }
  const looked = lookedThrough(result);
  const corrected = result.reading.corrected.map(([typedWord, read]) => `${typedWord} → ${read}`);
  const status = pending
    ? 'Searching the whole library…'
    : result.results.length
      ? `${result.total_matches} ${result.total_matches === 1 ? 'page matches' : 'pages match'}${
          result.total_matches > result.results.length
            ? `, showing the best ${result.results.length}`
            : ''
        }`
      : '';
  return (
    <section
      className="company-brain-search-results"
      aria-label="Search results"
      aria-busy={pending}
      data-pending={pending ? 'true' : undefined}
    >
      {status ? (
        <p className="company-brain-search-status rb-type-meta" role="status">
          {status}
        </p>
      ) : null}
      {!pending && corrected.length ? (
        <p className="company-brain-search-note rb-type-meta">Read as: {corrected.join(', ')}</p>
      ) : null}
      {!pending && result.reading.related.length && result.results.length ? (
        <p className="company-brain-search-note rb-type-meta">
          Also looked for: {result.reading.related.join(', ')}
        </p>
      ) : null}
      {!pending && !result.results.length ? (
        <p className="company-brain-tree-empty rb-type-body-sm" role="status">
          {result.searched.complete
            ? looked === null
              ? `Nothing in the Brain matches “${state.q}”, including close spellings and related words. ${COVERAGE_UNKNOWN_EMPTY} Try fewer or different words, or ask Binah.`
              : `Nothing in the Brain matches “${state.q}”. I looked through ${looked.toLocaleString()} pages, including close spellings and related words. Try fewer or different words, or ask Binah.`
            : `The whole-library search could not cover everything, so it cannot say “${state.q}” matches nothing. ${notCovered(result)} Try a longer or different word, or ask Binah.`}
        </p>
      ) : null}
      {result.results.length ? (
        <ul>
          {result.results.map(hit => (
            <li key={hit.page_key}>
              <Button
                layout="unstyled"
                className="company-brain-tree-page company-brain-search-hit rb-type-reader-row rb-focus-ring"
                aria-current={selectedKey === hit.page_key ? 'page' : undefined}
                onClick={event =>
                  onOpen(
                    { kind: 'page', pageKey: hit.page_key, revision: null, focusClaim: null },
                    event.metaKey || event.ctrlKey
                  )
                }
              >
                <span className="company-brain-search-hit-title" title={hit.title}>
                  {hit.title}
                </span>
                {hit.snippet ? (
                  <span className="company-brain-search-hit-snippet">
                    <MarkedSnippet
                      text={hit.snippet}
                      highlights={hit.highlights as [number, number][]}
                    />
                  </span>
                ) : null}
                <span className="company-brain-search-hit-meta">{hitMeta(hit)}</span>
              </Button>
            </li>
          ))}
        </ul>
      ) : null}
    </section>
  );
}
