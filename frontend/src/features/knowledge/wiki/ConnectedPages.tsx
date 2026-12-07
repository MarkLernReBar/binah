import { Button } from '@/design-system';
import { useState } from 'react';
import { humanize } from '../knowledgeFormat';
import { readerHref, type PageDestination } from './companyBrainReaderState';
import { usePageNeighbors } from './usePageNeighbors';
import type { PageNeighbor, PageNeighbors } from './wikiPageNeighborsContracts';

export type NeighborGroup = {
  relationship: string;
  heading: string;
  rows: PageNeighbor[];
};

/**
 * The counted groups of one page's connections, as rows a reader can open.
 *
 * Grouping is by relationship kind and ordering follows the server's newest-first order,
 * so a reload never reshuffles the groups. Each heading states the number of rows under
 * it and nothing else: a heading count is always the length of the list beneath it, never
 * a population this surface could not enumerate.
 */
export function neighborGroups(neighbors: PageNeighbor[]): NeighborGroup[] {
  const groups = new Map<string, PageNeighbor[]>();
  for (const neighbor of neighbors) {
    const rows = groups.get(neighbor.relationship);
    if (rows) rows.push(neighbor);
    else groups.set(neighbor.relationship, [neighbor]);
  }
  return [...groups.entries()].map(([relationship, rows]) => ({
    relationship,
    heading: humanize(relationship),
    rows,
  }));
}

/**
 * What a capped answer says about itself. The population is the server's own count, and
 * it is only ever printed beside rows that exist — "showing the first 50 of 66".
 */
export function coverageLine(data: PageNeighbors): string {
  const { coverage } = data;
  // The cap is measured on the server's edge window, before its own visibility filters,
  // so a page whose withheld edges were all unreadable reports truncation it did not
  // make. Only claim a cap when a connection was actually withheld.
  if (
    !coverage.truncated ||
    coverage.relationship_total === null ||
    coverage.rows >= coverage.relationship_total
  )
    // A row is one (page, relationship kind, direction): counting rows as pages would
    // say "2 connected pages" for one page reached two ways.
    return `${coverage.rows} ${coverage.rows === 1 ? 'connection' : 'connections'}`;
  // The sentence's stop belongs to the whole line, which may carry the depth-2 clause.
  return `Showing the first ${coverage.rows} of ${coverage.relationship_total} recorded connections`;
}

/** A failed read says what did not load and why, in plain words. Never an empty list or a bare number. */
export function refusalLine(state: { status: number | null; detail: string }): string {
  const status = state.status === null ? '' : ` (error ${state.status})`;
  // The detail often already ends in a stop ("Page unavailable."); one stop reads.
  const detail = state.detail.replace(/\.\s*$/, '');
  return `Connected pages could not be loaded${status}${detail ? `: ${detail}` : ''}.`;
}

/**
 * The whole sentence under the groups: the population, the hop it covers, one stop.
 *
 * A capped depth-2 answer used to read "...recorded connections. · including ...", a
 * finished sentence followed by a clause. The stop belongs to the composed line.
 */
export function coverageSentence(data: PageNeighbors): string {
  // Only claim the second hop when a row actually came through one: a depth-2 request
  // whose neighbors are all direct would otherwise describe a hop it never made.
  const through =
    data.depth === 2 && data.neighbors.some(neighbor => neighbor.via !== null)
      ? ' · including the pages this one reaches through its own connections'
      : '';
  // A page whose connections live in its own text can only be read outward, so the number
  // above counts what it states and not what states it. Saying so is the difference
  // between a bounded answer and a claim of a whole neighborhood.
  const outward =
    data.coverage.directions === 'outgoing' ? ' · incoming links are not included' : '';
  return `${coverageLine(data)}${through}${outward}.`;
}

export function ConnectedPages({
  pageKey,
  onOpen,
}: {
  pageKey: string;
  onOpen: (destination: PageDestination) => void;
}) {
  const { state, retry } = usePageNeighbors(pageKey);
  const [failedRetries, setFailedRetries] = useState(0);
  return (
    <section className="company-brain-neighbors" aria-label="Connected pages">
      <h2 className="rb-type-reader-section">Connected pages</h2>
      {state.phase === 'loading' ? (
        <p className="rb-type-meta" role="status">
          Reading this page's connections.
        </p>
      ) : state.phase === 'refused' ? (
        <>
          {/* Polite, not assertive: the links notice beside this one already speaks as
              an alert, and two alerts racing in one rail is noise. The styling matches so
              a failure reads the same way twice. */}
          <p className="rb-type-body-sm company-brain-error" role="status">
            {refusalLine(state)}
          </p>
          {state.retry && failedRetries < 3 ? (
            <Button
              label="Retry connections"
              size="sm"
              variant="secondary"
              icon="none"
              onClick={() => {
                setFailedRetries(count => count + 1);
                retry();
              }}
            />
          ) : null}
        </>
      ) : state.phase === 'ready' ? (
        state.data.neighbors.length ? (
          <>
            {neighborGroups(state.data.neighbors).map(group => (
              <div key={group.relationship} className="company-brain-neighbor-group">
                <h3 className="rb-type-reader-rail-heading">
                  {group.heading}, {group.rows.length}
                </h3>
                <ul>
                  {group.rows.map(row => {
                    const destination: PageDestination = {
                      kind: 'page',
                      pageKey: row.id,
                      revision: null,
                      focusClaim: null,
                    };
                    return (
                      <li key={`${row.id}:${row.relationship}:${row.direction}`}>
                        <a
                          href={readerHref(destination)}
                          onClick={event => {
                            if (!event.ctrlKey && !event.metaKey && !event.shiftKey) {
                              event.preventDefault();
                              onOpen(destination);
                            }
                          }}
                        >
                          {row.label}
                        </a>
                        <small className="rb-type-meta">
                          {humanize(row.relationship)} · {humanize(row.kind)} ·{' '}
                          {row.direction === 'outgoing' ? 'this page →' : '→ this page'}
                          {/* A second-hop row says which page it came through: a company
                              reached through a metro is not one the state records. */}
                          {row.via_label ? ` · via ${row.via_label}` : ''}
                        </small>
                      </li>
                    );
                  })}
                </ul>
              </div>
            ))}
            <p className="rb-type-meta">{coverageSentence(state.data)}</p>
          </>
        ) : state.data.coverage.directions === 'outgoing' ? (
          // An empty outgoing answer is still an outgoing answer: it says which half it
          // looked at, or a page with inbound links reads as a page with none.
          <p className="rb-type-body-sm">{coverageSentence(state.data)}</p>
        ) : (
          <p className="rb-type-body-sm">
            No connected pages are recorded for this page.
          </p>
        )
      ) : null}
    </section>
  );
}
