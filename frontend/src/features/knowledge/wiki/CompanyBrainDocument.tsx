import { ApiClientError } from '@/data/apiClient';
import { fetchKnowledgeClaim, type KnowledgeClaimDetail } from '@/data/organizationKnowledge';
import { Button, Pill } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { useEffect, useRef, useState } from 'react';
import { brainActorLabel } from '../brain/brainProposalReview';
import { KnowledgeBeliefChain } from '../KnowledgeBeliefChain';
import { humanize, quotedInteraction, shortDate } from '../knowledgeFormat';
import {
  historicalRevision,
  documentLinkPages,
  type ReaderDestination,
  type ReaderDocument,
} from './companyBrainReaderState';
import { WikiArticleBody } from './WikiArticleBody';
import { formatAuthorityLabel } from './CompanyBrainTree';
import { BEHAVIOUR_LABELS, GROUP_LABELS, entryGroup } from './WikiGraph';
import {
  changesCanContinue,
  type CatalogPage,
  type Link,
  type ReaderPage,
  type RecentChangePage,
} from './wikiCatalogContracts';

type Statement = Extract<ReaderPage['content'], { kind: 'accepted_claims' }>['statements'][number];
function Fact({
  statement,
  links,
  onOpen,
  onAuthorityLoss,
}: {
  statement: Statement;
  links: Link[];
  onAuthorityLoss?: () => void;
  onOpen: (destination: ReaderDestination) => void;
}) {
  const zone = useDisplayTimeZone();
  const [detail, setDetail] = useState<KnowledgeClaimDetail | null>(null);
  const [status, setStatus] = useState('');
  const epoch = useRef(0);
  const pending = useRef(false);
  useEffect(
    () => () => {
      epoch.current += 1;
    },
    []
  );
  async function loadChain() {
    if (pending.current) return;
    pending.current = true;
    const request = ++epoch.current;
    setStatus('Loading recorded chain');
    try {
      const result = await fetchKnowledgeClaim(statement.revision.revision_id);
      if (request !== epoch.current) return;
      if (result.claim.claim_id !== statement.revision.revision_id) {
        setStatus(
          'The exact historical evidence chain is not available here yet. Current lineage is not substituted.'
        );
        return;
      }
      setDetail(result);
      setStatus('');
    } catch (error) {
      if (request !== epoch.current) return;
      if (error instanceof ApiClientError && [401, 403].includes(error.status)) onAuthorityLoss?.();
      setStatus('This evidence chain could not be loaded.');
    } finally {
      if (request === epoch.current) pending.current = false;
    }
  }
  return (
    <section className="company-brain-fact">
      <div className="company-brain-literal rb-type-reader-prose">
        <WikiArticleBody body={statement.text} links={links} onOpenSubject={onOpen} />
      </div>
      {!statement.text_span.complete ? (
        <p className="rb-type-meta">Statement continues in the next content window.</p>
      ) : null}
      <p className="rb-type-meta">
        Cited source · {shortDate(statement.citation.observed_at, zone)}
      </p>
      <Button
        label="Read evidence and outcome chain"
        size="sm"
        variant="ghost"
        icon="none"
        onClick={() => void loadChain()}
      />
      <Button
        label="Open this claim revision"
        size="sm"
        variant="ghost"
        icon="none"
        onClick={() =>
          onOpen({
            kind: 'page',
            pageKey: statement.revision.revision_id,
            revision: statement.revision,
            focusClaim: statement.revision.revision_id,
            addressKind: 'claim_revision',
          })
        }
      />
      {status ? <p role="status">{status}</p> : null}
      {detail ? (
        <KnowledgeBeliefChain
          claim={detail.claim}
          interaction={quotedInteraction(detail.claim)}
          outcomeLineage={detail.outcome_lineage ?? []}
        />
      ) : null}
    </section>
  );
}
function Markdown({
  text,
  complete,
  links,
  onOpen,
}: {
  text: string;
  complete: boolean;
  links: Link[];
  onOpen: (destination: ReaderDestination) => void;
}) {
  return (
    <>
      <WikiArticleBody body={text} links={links} onOpenSubject={onOpen} />
      {!complete ? (
        <p className="rb-type-meta">Text continues. Load more content to read the rest.</p>
      ) : null}
    </>
  );
}
function StructuredValue({ value, depth = 0 }: { value: unknown; depth?: number }) {
  const zone = useDisplayTimeZone();
  if (value === null) return <span>Not recorded</span>;
  if (typeof value === 'boolean') return <span>{value ? 'Yes' : 'No'}</span>;
  if (typeof value === 'number') return <span>{value}</span>;
  if (typeof value === 'string') {
    if (/^\d{4}-\d{2}-\d{2}(?:T|$)/.test(value) && Number.isFinite(Date.parse(value)))
      return <span>{shortDate(value, zone)}</span>;
    const reference = /^[0-9a-f]{8}-[0-9a-f-]{27,}$/i.test(value) || /^[a-z_]+:[^ ]+$/.test(value);
    return reference ? (
      <details>
        <summary>Recorded reference</summary>
        <code>{value}</code>
      </details>
    ) : (
      <span>{value.includes('_') && !value.includes(' ') ? humanize(value) : value}</span>
    );
  }
  if (Array.isArray(value))
    return (
      <ul>
        {value.map((item, index) => (
          <li key={index}>
            <StructuredValue value={item} depth={depth + 1} />
          </li>
        ))}
      </ul>
    );
  if (typeof value === 'object')
    return (
      <dl>
        {Object.entries(value).map(([key, item]) => (
          <div key={key}>
            <dt className="rb-type-meta">{humanize(key)}</dt>
            <dd>
              <StructuredValue value={item} depth={depth + 1} />
            </dd>
          </div>
        ))}
      </dl>
    );
  return <span>Not recorded</span>;
}
function StructuredComponent({ text }: { text: string }) {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch {
    return <p role="alert">These recorded document details could not be decoded.</p>;
  }
  return <StructuredValue value={value} />;
}

/**
 * What an empty window that could not finish says.
 *
 * One sentence for both stops that mean it: the server's own `window_exhausted`,
 * and an incomplete page that did not advance. The reader must never dress the
 * second as "more remain".
 */
const UNFINISHED_WINDOW =
  'No events in this window. The read could not finish checking older events within its time limit, so it stopped here rather than offering more.';

/** Why a completed page has no rows, in the server's own terms. */
function recentChangesEmptyCopy(changes: RecentChangePage): string {
  const { scan } = changes;
  switch (scan.stop) {
    case 'authorized_library_empty':
      return 'No changes are within your access.';
    case 'no_authorized_events':
      return scan.scanned_events <= 1
        ? 'No changes within your access in the most recent recorded event. Older events were not checked.'
        : `No changes within your access in the ${scan.scanned_events} most recent recorded events. Older events were not checked.`;
    case 'ledger_exhausted':
      return scan.scanned_events > 0
        ? 'No changes are within your access.'
        : 'No recorded changes.';
    case 'window_exhausted':
      return UNFINISHED_WINDOW;
    case 'limit_reached':
    case 'continuation':
      return scan.advanced ? 'No recorded changes.' : UNFINISHED_WINDOW;
  }
}

export function CompanyBrainDocument({
  document,
  destination,
  catalog,
  catalogBusy,
  catalogError,
  changes,
  onOpen,
  onLoadChanges,
  onLoadMoreIndex,
  onAuthorityLoss,
  busy,
}: {
  document: ReaderDocument | null;
  destination: ReaderDestination;
  catalog: CatalogPage | null;
  catalogBusy: boolean;
  catalogError: string;
  changes: RecentChangePage | null;
  onOpen: (destination: ReaderDestination, newTab?: boolean) => void;
  onLoadChanges: () => void;
  /** Reads the next catalog page for the library's current search. */
  onLoadMoreIndex: () => void;
  onAuthorityLoss?: () => void;
  busy: boolean;
}) {
  // The index's load-more control unmounts on the last page, so focus moves to the status line
  // that stays mounted once a read the reader started from that control has finished.
  const zone = useDisplayTimeZone();
  const indexStatus = useRef<HTMLParagraphElement>(null);
  const loadingMore = useRef(false);
  const [selectedIndexGroup, setSelectedIndexGroup] = useState<string>('');
  useEffect(() => {
    if (catalogBusy || !loadingMore.current) return;
    loadingMore.current = false;
    // Focus moves only where a removed control's focus falls; if the reader has moved on, leave it.
    const active = window.document.activeElement;
    if (active && active !== window.document.body) return;
    indexStatus.current?.focus();
  }, [catalogBusy]);
  const recentWindow = catalog?.answer_bound?.recent_window;
  const recentLine = recentWindow?.older_revisions_not_loaded
    ? `Showing the ${recentWindow.revisions_considered} most recent pages. Older pages are not loaded yet.`
    : null;
  if (destination.kind === 'index') {
    const allEntries = catalog?.entries ?? [];
    const groupCounts = new Map<string, number>();
    for (const entry of allEntries) {
      const grp = entryGroup(entry);
      groupCounts.set(grp, (groupCounts.get(grp) ?? 0) + 1);
    }
    const availableGroups = Array.from(groupCounts.entries());
    const visibleEntries =
      selectedIndexGroup && groupCounts.has(selectedIndexGroup)
        ? allEntries.filter(entry => entryGroup(entry) === selectedIndexGroup)
        : allEntries;

    return (
      <article className="company-brain-document">
        {/* Not a focus target: nothing focuses the index title. Opening the index
            from the Pages tree leaves focus on that tree button, which survives the
            navigation, and an inert tabIndex would only claim a landing place no
            path uses. */}
        <h2 className="rb-type-reader-title">Brain index</h2>
        <p className="rb-type-reader-prose">
          Read what your company knows, the sources behind it, and how it connects.
        </p>
        {availableGroups.length >= 2 ? (
          <div
            role="group"
            aria-label="Filter Brain index by domain category"
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              gap: 'var(--rb-space-xs)',
              marginBottom: 'var(--rb-space-sm)',
            }}
          >
            <Button
              label={`All categories (${allEntries.length})`}
              variant={selectedIndexGroup === '' ? 'primary' : 'secondary'}
              size="sm"
              icon="none"
              onClick={() => setSelectedIndexGroup('')}
            />
            {availableGroups.map(([grp, count]) => {
              const grpLabel = GROUP_LABELS[grp as keyof typeof GROUP_LABELS] ?? grp;
              return (
                <Button
                  key={grp}
                  label={`${grpLabel} (${count})`}
                  variant={selectedIndexGroup === grp ? 'primary' : 'secondary'}
                  size="sm"
                  icon="none"
                  onClick={() => setSelectedIndexGroup(prev => (prev === grp ? '' : grp))}
                />
              );
            })}
          </div>
        ) : null}
        <div className="company-brain-index">
          <h3 className="rb-type-reader-section">Library pages</h3>
          {visibleEntries.map(entry => {
            const grpLabel = GROUP_LABELS[entryGroup(entry)];
            const typeLabel = entry.classification.brain_type?.label;
            const prefix =
              typeLabel && grpLabel ? `${grpLabel} · ${typeLabel} · ` : '';
            return (
              <Button
                key={entry.page_key}
                layout="unstyled"
                className="company-brain-index-row rb-focus-ring"
                onClick={() =>
                  onOpen({ kind: 'page', pageKey: entry.page_key, revision: null, focusClaim: null })
                }
              >
                <strong>{entry.title}</strong>
                <span>
                  {prefix}
                  {formatAuthorityLabel(entry.eligibility.authority_label)} ·{' '}
                  {entry.updated_at ? shortDate(entry.updated_at, zone) : 'Updated date not recorded'}
                </span>
              </Button>
            );
          })}
        </div>
        <p ref={indexStatus} tabIndex={-1} className="rb-type-meta" role="status">
          {catalog
            ? catalogError ||
              recentLine ||
              (catalog.pagination.complete
                ? 'These are the authorized results for the current library search.'
                : 'The index is partial. Load the next page of authorized results to continue.')
            : catalogBusy
              ? 'The library is still loading. The index appears when it answers.'
              : catalogError
                ? 'The library did not load, so the index is empty. Use Reload library in the left pane to try again.'
                : 'The library has not loaded yet.'}
        </p>
        {catalog && !catalog.pagination.complete ? (
          <Button
            label="Load more index pages"
            variant="secondary"
            size="sm"
            icon="none"
            disabled={catalogBusy}
            onClick={() => {
              loadingMore.current = true;
              onLoadMoreIndex();
            }}
          />
        ) : null}
      </article>
    );
  }
  if (destination.kind === 'recent')
    return (
      <article className="company-brain-document">
        <h2 className="rb-type-reader-title" tabIndex={-1}>
          Recent changes
        </h2>
        <p className="rb-type-reader-prose">
          Recorded events and exact revisions, under your current access.
        </p>
        {changes?.entries.map((row, index) => (
          <section key={index} className="company-brain-change">
            <h3 className="rb-type-reader-section">{row.page_title ?? 'Title not recorded'}</h3>
            <p className="rb-type-meta">
              {humanize(row.change)} · Page title recorded for this change
            </p>
            <p>
              {shortDate(row.changed_at, zone)} ·{' '}
              {row.actor ? brainActorLabel(row.actor) : 'Author not recorded'}
            </p>
            {row.reason_preview ? (
              <p className="company-brain-literal">
                {row.reason_preview.text}
                {row.reason_preview.complete ? '' : ' · Preview only'}
              </p>
            ) : (
              <p>No reason recorded.</p>
            )}
            <Button
              label={`Open ${row.page_title ?? 'untitled page'} at this revision`}
              size="sm"
              variant="secondary"
              icon="none"
              onClick={() =>
                onOpen({
                  kind: 'page',
                  pageKey: row.page_key,
                  revision: historicalRevision(row.revision),
                  focusClaim:
                    row.revision.kind === 'accepted_claim' ? row.revision.revision_id : null,
                })
              }
            />
          </section>
        ))}
        {changes && !changes.entries.length ? (
          <p>
            {changes.scan.advanced ? (
              <>
                No events in this window.{' '}
                {changes.pagination.complete ? null : 'More remain to check.'}
              </>
            ) : (
              recentChangesEmptyCopy(changes)
            )}
          </p>
        ) : null}
        {/* A control is only offered when the next request starts somewhere this
            one did not. `complete` alone is not enough: an answer that recorded
            nothing also reports itself incomplete, and continuing it asked the
            server for the same window again, forever. */}
        {!changes || changesCanContinue(changes) ? (
          <Button
            label={changes ? 'Load more changes' : 'Load recent changes'}
            variant="secondary"
            icon="none"
            disabled={busy}
            onClick={onLoadChanges}
          />
        ) : null}
      </article>
    );
  if (!document) return null;
  const { page } = document;
  const links = documentLinkPages(document).flatMap(window => window.links);
  const content = page.content;
  const confidence = page.properties.find(
    property => property.key === 'confidence' && property.text_span?.complete
  )?.text;
  return (
    <article className="company-brain-document" data-testid="company-brain-document">
      <h2 className="rb-type-reader-title" tabIndex={-1}>
        {page.entry.title}
      </h2>
      <div className="company-brain-properties">
        <Pill
          label={page.mode === 'historical' ? 'Historical revision' : 'Current read'}
          tone="neutral"
        />
        {links.length > 0 ? (
          <Pill
            label={`${links.length} connected wiki link${links.length === 1 ? '' : 's'}`}
            tone="accent"
          />
        ) : null}
        {page.entry.classification.brain_type ? (
          <span className="rb-type-meta">
            {[
              page.entry.classification.brain_type.label,
              GROUP_LABELS[entryGroup(page.entry)],
              BEHAVIOUR_LABELS[page.entry.classification.brain_type.behaviour],
            ].join(' · ')}
          </span>
        ) : null}
        <span className="rb-type-meta">
          {page.entry.updated_at
            ? `Updated ${shortDate(page.entry.updated_at, zone)}`
            : 'Updated date not recorded'}
        </span>
        <span className="rb-type-meta">
          {confidence ? `Confidence: ${humanize(confidence)}` : 'Confidence not recorded'}
        </span>
      </div>
      {content.kind === 'native_brain' ? (
        <p className="rb-type-body-sm">
          Accepted in Brain ·{' '}
          {page.entry.eligibility.authored_context === 'eligible'
            ? 'Available as authored context to connected readers.'
            : 'Included in the core pack for connected readers.'}
        </p>
      ) : null}
      <dl className="company-brain-properties">
        {page.properties.map(property => (
          <div key={property.key}>
            <dt className="rb-type-meta">{humanize(property.key)}</dt>
            <dd className="company-brain-literal rb-type-reader-row">
              {property.text ?? 'Not recorded'}
              {property.text_span && !property.text_span.complete ? ' · Continues' : ''}
            </dd>
          </div>
        ))}
      </dl>
      {content.kind === 'accepted_claims'
        ? content.statements.map(statement => (
            <Fact
              key={statement.revision.revision_id}
              statement={statement}
              links={links}
              onOpen={onOpen}
              onAuthorityLoss={onAuthorityLoss}
            />
          ))
        : null}
      {content.kind === 'authored_article' || content.kind === 'native_brain' ? (
        <Markdown
          text={content.markdown}
          complete={content.markdown_span.complete}
          links={links}
          onOpen={onOpen}
        />
      ) : null}
      {content.kind === 'native_brain' ? (
        <>
          {content.claims.map(claim => (
            <section key={claim.id}>
              <div className="company-brain-literal rb-type-reader-prose">
                <WikiArticleBody body={claim.text} links={links} onOpenSubject={onOpen} />
              </div>
              <p className="rb-type-meta">
                {claim.text_span.complete ? '' : 'Claim continues · '}
                Cited source · {shortDate(claim.observed_at, zone)}
              </p>
            </section>
          ))}
          {content.revision_reason ? (
            <section aria-label="Recorded revision reason">
              <h3 className="rb-type-reader-section">Why this revision was recorded</h3>
              <p className="company-brain-literal">{content.revision_reason.text}</p>
              {!content.revision_reason.text_span.complete ? (
                <p>Reason continues in the next window.</p>
              ) : null}
            </section>
          ) : (
            <p className="rb-type-meta">
              {page.content_window.complete
                ? 'No immutable reason recorded.'
                : 'Revision details are not complete yet.'}
            </p>
          )}
        </>
      ) : null}
      {content.kind === 'governed_document' ? (
        <>
          {content.slots.map(slot => (
            <section key={slot.key}>
              <h3 className="rb-type-reader-section">{humanize(slot.key)}</h3>
              <p className="company-brain-literal">{slot.text ?? 'Not recorded'}</p>
              {slot.citations.map(citation => (
                <p key={citation.revision_id} className="rb-type-meta">
                  Cited source · {shortDate(citation.observed_at, zone)}
                </p>
              ))}
            </section>
          ))}
          {content.components.map(component => (
            <section key={`${component.field}:${component.key}`}>
              <h3 className="rb-type-reader-section">{humanize(component.field)}</h3>
              {component.availability === 'unavailable' ? (
                <p>Not available</p>
              ) : component.representation === 'json' && component.text_span.complete ? (
                <StructuredComponent text={component.text} />
              ) : (
                <p className="company-brain-literal">
                  {component.text}
                  {!component.text_span.complete
                    ? ' · This field continues in the next window.'
                    : ''}
                </p>
              )}
              {component.citations.map(citation => (
                <p key={citation.revision_id} className="rb-type-meta">
                  Cited source · {shortDate(citation.observed_at, zone)}
                </p>
              ))}
            </section>
          ))}
        </>
      ) : null}
      {content.kind === 'derived_view' ? (
        <>
          <p>This is a derived view of the authorized library.</p>
          {content.members.map(member => (
            <Button
              key={member.page_key}
              label={member.title}
              variant="ghost"
              icon="none"
              onClick={() =>
                onOpen({ kind: 'page', pageKey: member.page_key, revision: null, focusClaim: null })
              }
            />
          ))}
        </>
      ) : null}
      <footer className="rb-type-meta">
        {page.entry.updated_at
          ? `Last updated ${shortDate(page.entry.updated_at, zone)}`
          : 'Last updated date not recorded'}
        {links.length ? '' : ' · No links recorded yet'}
      </footer>
    </article>
  );
}
