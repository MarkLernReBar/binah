import { ApiClientError } from '@/data/apiClient';
import { projectKnowledgeGraph } from '@/data/knowledgeGraphProjection';
import {
  compareKnowledgeProfiles,
  type ContextProfileDetail,
  type KnowledgeClaim,
  type KnowledgePagination,
  type KnowledgeProfileComparison,
  type KnowledgeRelationship,
  type KnowledgeSelection,
} from '@/data/organizationKnowledge';
import {
  Banner,
  Button,
  Card,
  DcIcon,
  EmptyState,
  IconButton,
  Input,
  ResearchTable,
  Select,
  Skeleton,
} from '@/design-system';
import { compactBand, resolveCompactState } from '@/app/useCompactShell';
import { useQuery } from '@tanstack/react-query';
import type { ColDef } from 'ag-grid-community';
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import {
  ageLabel,
  basisLabel,
  claimSourceName,
  humanize,
  subjectLabel,
  zonedHeader,
  type KnowledgeDateOptions,
} from './knowledgeFormat';
import { KnowledgeGraphCanvas } from './KnowledgeGraphCanvas';

export function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : 'We could not load your company knowledge.';
}

const KNOWLEDGE_SLOW_LOAD_MS = 8000;

export function KnowledgeLoading() {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    const timer = setTimeout(() => setSlow(true), KNOWLEDGE_SLOW_LOAD_MS);
    return () => clearTimeout(timer);
  }, []);
  return (
    <div className="knowledge-loading" aria-label="Fetching organizational knowledge">
      {slow ? (
        <p role="status">
          This is taking longer than usual; it is still loading and nothing has been changed.
        </p>
      ) : null}
      <div className="knowledge-loading-title">
        <Skeleton height={30} />
      </div>
      <div className="knowledge-loading-copy">
        <Skeleton height={16} />
      </div>
      <div className="knowledge-metric-grid">
        {[0, 1, 2, 3].map(index => (
          <Skeleton key={index} height={112} radius={16} />
        ))}
      </div>
      <Skeleton height={360} radius={16} />
    </div>
  );
}

export function PageError({ message, onRetry }: { message: string; onRetry: () => void }) {
  const denied = /permission|access|403/i.test(message);
  return (
    <Card>
      <EmptyState
        glyph={denied ? 'shield' : 'refresh'}
        title={denied ? 'You cannot open this knowledge' : 'Your company knowledge did not load'}
        body={
          denied
            ? 'Ask an organization admin for access. Hidden claims and counts stay private.'
            : `${message} Your work was not changed.`
        }
      >
        {denied ? null : <Button label="Load knowledge again" icon="refresh" onClick={onRetry} />}
      </EmptyState>
    </Card>
  );
}

function claimBasis(claim: KnowledgeClaim | undefined): string {
  return basisLabel(claim?.epistemic_class);
}

function claimScope(claim: KnowledgeClaim | undefined): string {
  return (
    Object.entries(claim?.context_dimensions ?? {})
      .flatMap(([key, values]) => values.map(value => `${humanize(key)} · ${humanize(value)}`))
      .join(', ') || 'Company-wide'
  );
}

function claimSource(claim: KnowledgeClaim | undefined): string {
  return claimSourceName(claim?.evidence);
}

function claimUsage(
  claim: KnowledgeClaim | undefined,
  timeZone: string | undefined,
  options: KnowledgeDateOptions = {}
): string {
  const usage = claim?.usage;
  return usage?.count
    ? `${usage.count} · ${ageLabel(usage.last_used_at, timeZone, options)}`
    : 'Not yet';
}

/** The Explore grid columns; the date columns name the display zone in the header, not each cell. */
function knowledgeTableColumns(timeZone: string | undefined): ColDef<KnowledgeClaim>[] {
  const unlabelled = { withZoneName: false };
  return [
    { field: 'text', headerName: 'Claim', flex: 2, minWidth: 280 },
    { headerName: 'Basis', valueGetter: params => claimBasis(params.data), minWidth: 130 },
    {
      headerName: 'Scope',
      valueGetter: params => claimScope(params.data),
      flex: 1.5,
      minWidth: 180,
    },
    { headerName: 'Source', valueGetter: params => claimSource(params.data), minWidth: 150 },
    {
      headerName: zonedHeader('Last seen', timeZone),
      valueGetter: params => ageLabel(params.data?.as_of, timeZone, unlabelled),
      minWidth: 120,
    },
    {
      headerName: zonedHeader('Used', timeZone),
      valueGetter: params => claimUsage(params.data, timeZone, unlabelled),
      minWidth: 120,
    },
  ];
}

function KnowledgeTable({
  claims,
  onSelect,
}: {
  claims: KnowledgeClaim[];
  onSelect: (id: string) => void;
}) {
  const zone = useDisplayTimeZone();
  const columns = useMemo(() => knowledgeTableColumns(zone), [zone]);
  return (
    <ResearchTable
      ariaLabel="Knowledge results"
      rows={claims}
      columns={columns}
      getRowId={claim => claim.claim_id}
      height={560}
      onRowClick={claim => onSelect(claim.claim_id)}
      emptyTitle="No accepted knowledge matches this view"
      emptyBody="Clear the search or choose another profile."
    />
  );
}

/**
 * Narrow Explore regions get cards instead of the 1260px desktop grid
 * (DESIGN.md §8: mobile lists become cards, fixed desktop columns are
 * forbidden). The width is measured on the stable `.knowledge-explore` box, so
 * swapping the list cannot feed the measurement that drove it.
 */
function useCompactResults(threshold = 600) {
  const containerRef = useRef<HTMLDivElement>(null);
  const band = useMemo(() => compactBand(threshold), [threshold]);
  const [compact, setCompact] = useState(false);

  useLayoutEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const applyWidth = (width: number) => {
      if (width <= 0) return;
      setCompact(previous => resolveCompactState(previous, width < band.enter, width >= band.exit));
    };
    applyWidth(container.getBoundingClientRect().width);

    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(entries => {
      const width = entries[0]?.contentRect.width;
      if (width != null) applyWidth(width);
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, [band.enter, band.exit]);

  return { containerRef, compact };
}

function ClaimCards({
  claims,
  onSelect,
}: {
  claims: KnowledgeClaim[];
  onSelect: (id: string) => void;
}) {
  const zone = useDisplayTimeZone();
  return (
    <ul className="knowledge-claim-cards" aria-label="Knowledge results">
      {claims.map(claim => (
        <li className="knowledge-claim-card" key={claim.claim_id}>
          <Button
            type="button"
            layout="unstyled"
            className="rb-focus-ring rb-touch-target"
            onClick={() => onSelect(claim.claim_id)}
          >
            <strong>{claim.text}</strong>
            <dl>
              <div>
                <dt>Basis</dt>
                <dd>{claimBasis(claim)}</dd>
              </div>
              <div>
                <dt>Scope</dt>
                <dd>{claimScope(claim)}</dd>
              </div>
              <div>
                <dt>Source</dt>
                <dd>{claimSource(claim)}</dd>
              </div>
              <div>
                <dt>Last seen</dt>
                <dd>{ageLabel(claim.as_of, zone)}</dd>
              </div>
              <div>
                <dt>Used</dt>
                <dd>{claimUsage(claim, zone)}</dd>
              </div>
            </dl>
          </Button>
        </li>
      ))}
    </ul>
  );
}

export function KnowledgePageControls({
  pagination,
  noun = 'entries',
  hasPrevious,
  onPrevious,
  onNext,
}: {
  pagination: KnowledgePagination;
  noun?: string;
  hasPrevious: boolean;
  onPrevious: () => void;
  onNext: () => void;
}) {
  return (
    <nav className="knowledge-page-controls" aria-label="Knowledge result pages">
      <p aria-live="polite">
        <strong>{pagination.returned_count}</strong> on this page ·{' '}
        <strong>{pagination.count.toLocaleString()}</strong> {noun} in this view
      </p>
      <div>
        <Button
          label="Previous page"
          variant="secondary"
          size="sm"
          icon="none"
          disabled={!hasPrevious}
          onClick={onPrevious}
        />
        <Button
          label="Next page"
          variant="secondary"
          size="sm"
          icon="none"
          disabled={!pagination.has_more}
          onClick={onNext}
        />
      </div>
    </nav>
  );
}

function KnowledgeToolbar({
  profiles,
  selectedProfile,
  searchDraft,
  onSearchDraft,
  onSearch,
  onClearSearch,
  onProfile,
  onCompare,
}: {
  profiles: ContextProfileDetail[];
  selectedProfile: string;
  searchDraft: string;
  onSearchDraft: (value: string) => void;
  onSearch: () => void;
  onClearSearch: () => void;
  onProfile: (id: string) => void;
  onCompare?: () => void;
}) {
  const searchInputRef = useRef<HTMLInputElement>(null);

  return (
    <form
      className="knowledge-toolbar"
      noValidate
      onSubmit={event => {
        event.preventDefault();
        onSearch();
      }}
    >
      <div className="knowledge-search">
        <Input
          ref={searchInputRef}
          type="search"
          icon="search"
          aria-label="Search organizational knowledge"
          placeholder="Search what we know about..."
          value={searchDraft}
          // The Input styles its element inline, so the clear button's row is
          // reserved the same way: without it the query runs under the button.
          style={searchDraft ? { paddingRight: 'var(--rb-space-3xl)' } : undefined}
          onChange={event => onSearchDraft(event.currentTarget.value)}
        />
        {searchDraft ? (
          <IconButton
            icon="close"
            variant="ghost"
            size={32}
            label="Clear search"
            className="knowledge-search-clear"
            onClick={() => {
              onClearSearch();
              searchInputRef.current?.focus();
            }}
          />
        ) : null}
      </div>
      <div className="knowledge-profile-select">
        <Select
          aria-label="Context Profile lens"
          value={selectedProfile}
          placeholder="Everything the company knows"
          options={[
            { label: 'Everything the company knows', value: '' },
            ...profiles.map(profile => ({ label: profile.name, value: profile.id })),
          ]}
          onChange={onProfile}
        />
      </div>
      <span className="knowledge-toolbar-spacer" />
      {onCompare && profiles.length > 1 ? (
        <Button label="Compare lenses" variant="ghost" size="sm" icon="none" onClick={onCompare} />
      ) : null}
      <Button
        layout="surface"
        className="knowledge-search-submit"
        type="submit"
        aria-label="Search knowledge"
      >
        <DcIcon name="search" size={16} />
      </Button>
    </form>
  );
}

export function KnowledgeContextComparison({
  claims,
  relationships,
  profiles,
  selectedProfile,
  searchDraft,
  selection,
  workspaceState,
  onSearchDraft,
  onSearch,
  onClearSearch,
  onSelectClaim,
  onProfile,
  onClearProfile,
  onCompare,
  onShowExcluded,
  onCloseState,
  pagination,
  hasPreviousPage,
  onPreviousPage,
  onNextPage,
}: {
  claims: KnowledgeClaim[];
  relationships: KnowledgeRelationship[];
  profiles: ContextProfileDetail[];
  selectedProfile: string;
  searchDraft: string;
  selection: KnowledgeSelection;
  workspaceState: string;
  onSearchDraft: (value: string) => void;
  onSearch: () => void;
  onClearSearch: () => void;
  onSelectClaim: (id: string) => void;
  onProfile: (id: string) => void;
  onClearProfile: () => void;
  onCompare: () => void;
  onShowExcluded: () => void;
  onCloseState: () => void;
  pagination: KnowledgePagination;
  hasPreviousPage: boolean;
  onPreviousPage: () => void;
  onNextPage: () => void;
}) {
  const { containerRef, compact } = useCompactResults();
  const [leftProfile, setLeftProfile] = useState('');
  const [rightProfile, setRightProfile] = useState('');
  const [comparisonPartition, setComparisonPartition] =
    useState<KnowledgeProfileComparison['partition']>('shared');
  const [comparisonCursors, setComparisonCursors] = useState<string[]>([]);

  useEffect(() => {
    if (profiles.length < 2) return;
    setLeftProfile(value => value || profiles[0].id);
    setRightProfile(value => value || profiles[1].id);
  }, [profiles]);

  const comparisonCursor = comparisonCursors.at(-1);
  const comparisonQuery = useQuery({
    queryKey: [
      'knowledge-profile-comparison',
      leftProfile,
      rightProfile,
      comparisonPartition,
      comparisonCursor,
    ],
    queryFn: () =>
      compareKnowledgeProfiles({
        leftProfile,
        rightProfile,
        partition: comparisonPartition,
        pageSize: 72,
        cursor: comparisonCursor,
      }),
    enabled:
      workspaceState === 'compare' &&
      Boolean(leftProfile && rightProfile && leftProfile !== rightProfile),
  });
  const excludedModel = useMemo(
    () => projectKnowledgeGraph({ claims, relationships }),
    [claims, relationships]
  );
  const denied = workspaceState === 'denied' || Boolean(selection.missing_required_sources?.length);
  const excludedSampleIsTruncated = selection.excluded.length < selection.excluded_count;
  const exclusionReasonTotals = Object.entries(selection.excluded_reason_counts ?? {});
  return (
    <div className="knowledge-explore" ref={containerRef} data-knowledge-results-measure>
      <KnowledgeToolbar
        profiles={profiles}
        selectedProfile={selectedProfile}
        searchDraft={searchDraft}
        onSearchDraft={onSearchDraft}
        onSearch={onSearch}
        onClearSearch={onClearSearch}
        onProfile={onProfile}
        onCompare={onCompare}
      />

      {selection.mode === 'profile' && !denied ? (
        <div className="knowledge-lens-receipt" role="status">
          <div>
            <strong>
              {selection.included_count} of {selection.included_count + selection.excluded_count}{' '}
              claims passed this lens
            </strong>
            <span>
              {selection.excluded_count} excluded. Every hidden claim remains in Organizational
              Knowledge.
            </span>
            <span>Recorded</span>
          </div>
          <Button label="Show all knowledge" variant="ghost" icon="none" onClick={onClearProfile} />
          {selection.excluded_count ? (
            <Button
              label="Why claims are excluded"
              variant="ghost"
              icon="none"
              onClick={onShowExcluded}
            />
          ) : null}
        </div>
      ) : null}

      {workspaceState === 'compare' ? (
        <section className="knowledge-compare" aria-labelledby="knowledge-compare-title">
          <div className="knowledge-compare-heading">
            <div>
              <p className="knowledge-overline">Lens comparison</p>
              <h2 id="knowledge-compare-title">One knowledge base, two views</h2>
            </div>
            <Button
              label="Close comparison"
              variant="secondary"
              size="sm"
              icon="none"
              onClick={onCloseState}
            />
          </div>
          <div className="knowledge-compare-controls">
            <label>
              <span>First Context Profile</span>
              <Select
                aria-label="First Context Profile"
                value={leftProfile}
                options={profiles.map(profile => ({ label: profile.name, value: profile.id }))}
                onChange={value => {
                  setLeftProfile(value);
                  setComparisonCursors([]);
                }}
              />
            </label>
            <label>
              <span>Second Context Profile</span>
              <Select
                aria-label="Second Context Profile"
                value={rightProfile}
                options={profiles.map(profile => ({ label: profile.name, value: profile.id }))}
                onChange={value => {
                  setRightProfile(value);
                  setComparisonCursors([]);
                }}
              />
            </label>
            <label>
              <span>Comparison set</span>
              <Select
                aria-label="Comparison set"
                value={comparisonPartition}
                options={[
                  { label: 'Shared knowledge', value: 'shared' },
                  { label: 'Only in first profile', value: 'left_only' },
                  { label: 'Only in second profile', value: 'right_only' },
                ]}
                onChange={value => {
                  setComparisonPartition(value as KnowledgeProfileComparison['partition']);
                  setComparisonCursors([]);
                }}
              />
            </label>
          </div>
          {leftProfile === rightProfile && leftProfile ? (
            <Banner
              tone="warn"
              title="Choose two different Context Profiles"
              message="A comparison needs two distinct selections."
              dismissible={false}
            />
          ) : comparisonQuery.isError ? (
            <PageError
              message={
                comparisonQuery.error instanceof ApiClientError &&
                comparisonQuery.error.status === 409
                  ? 'Knowledge changed. Reload the comparison.'
                  : errorMessage(comparisonQuery.error)
              }
              onRetry={() => {
                if (comparisonCursors.length) {
                  setComparisonCursors([]);
                  return;
                }
                void comparisonQuery.refetch();
              }}
            />
          ) : comparisonQuery.data ? (
            <div className="knowledge-compare-results">
              <div className="knowledge-compare-stage">
                <section className="knowledge-compare-orbit is-left">
                  <div className="knowledge-compare-label">
                    <strong>{comparisonQuery.data.profiles.left.name}</strong>
                    <span>
                      {comparisonQuery.data.selections.left.included_count} selected · version{' '}
                      {comparisonQuery.data.profiles.left.revision}
                    </span>
                  </div>
                </section>
                <div className="knowledge-compare-shared">
                  <span>{humanize(comparisonQuery.data.partition)}</span>
                  <strong>
                    {comparisonQuery.data.counts[comparisonQuery.data.partition]} claims
                  </strong>
                </div>
                <section className="knowledge-compare-orbit is-right">
                  <div className="knowledge-compare-label">
                    <strong>{comparisonQuery.data.profiles.right.name}</strong>
                    <span>
                      {comparisonQuery.data.selections.right.included_count} selected · version{' '}
                      {comparisonQuery.data.profiles.right.revision}
                    </span>
                  </div>
                </section>
              </div>
              <p className="knowledge-inline-receipt">
                These counts come from each complete authorized selection, not only the claims on
                this page.
              </p>
              {compact ? (
                <ClaimCards
                  claims={comparisonQuery.data.claims}
                  onSelect={claim => {
                    onCloseState();
                    onSelectClaim(claim);
                  }}
                />
              ) : (
                <KnowledgeTable
                  claims={comparisonQuery.data.claims}
                  onSelect={claim => {
                    onCloseState();
                    onSelectClaim(claim);
                  }}
                />
              )}
              <KnowledgePageControls
                pagination={comparisonQuery.data.pagination}
                hasPrevious={comparisonCursors.length > 0}
                onPrevious={() => setComparisonCursors(cursors => cursors.slice(0, -1))}
                onNext={() => {
                  if (comparisonQuery.data?.pagination.next_cursor) {
                    setComparisonCursors(cursors => [
                      ...cursors,
                      comparisonQuery.data!.pagination.next_cursor,
                    ]);
                  }
                }}
              />
            </div>
          ) : (
            <KnowledgeLoading />
          )}
        </section>
      ) : workspaceState === 'excluded' ? (
        <div className="knowledge-excluded-layout">
          <div className="knowledge-excluded-map" aria-hidden="true" inert>
            <KnowledgeGraphCanvas
              model={excludedModel}
              readOnly
              onSelectClaim={() => undefined}
              onSelectType={() => undefined}
            />
          </div>
          <aside className="knowledge-excluded-drawer">
            <div className="knowledge-card-heading">
              <div>
                <p className="knowledge-overline">Outside this lens</p>
                <h2>Why this knowledge stayed out</h2>
              </div>
              <Button label="Close" variant="ghost" size="sm" icon="none" onClick={onCloseState} />
            </div>
            <Banner
              tone="warn"
              title={`${selection.excluded_count} claims were withheld`}
              message="They remain accepted Organizational Knowledge. This profile cannot place them in Binah's context."
              dismissible={false}
            />
            {excludedSampleIsTruncated ? (
              <p className="knowledge-excluded-sample-note">
                Showing {selection.excluded.length} examples; reason totals cover all{' '}
                {selection.excluded_count}.
              </p>
            ) : null}
            {exclusionReasonTotals.length ? (
              <section
                className="knowledge-excluded-totals"
                aria-labelledby="exclusion-reason-totals"
              >
                <h3 id="exclusion-reason-totals">Reason totals</h3>
                <dl>
                  {exclusionReasonTotals.map(([reason, count]) => (
                    <div key={reason}>
                      <dt>{humanize(reason)}</dt>
                      <dd>{count.toLocaleString()}</dd>
                    </div>
                  ))}
                </dl>
              </section>
            ) : null}
            <div className="knowledge-excluded-reasons">
              {selection.excluded.map((item, index) => (
                <article key={item.claim_id ?? `${item.subject_ref}-${index}`}>
                  <strong>
                    {item.subject_ref
                      ? subjectLabel(item.subject_ref)
                      : `Excluded item ${index + 1}`}
                  </strong>
                  <p>{humanize(item.reason ?? 'outside profile scope')}</p>
                </article>
              ))}
            </div>
            <p className="knowledge-inline-receipt">
              Selection {selection.selection_hash?.slice(0, 12) ?? 'recorded'} · excluded content
              was not disclosed.
            </p>
          </aside>
        </div>
      ) : denied ? (
        <section className="knowledge-denied-state" aria-labelledby="knowledge-denied-title">
          <span className="knowledge-denied-icon">
            <DcIcon name="shield" size={32} />
          </span>
          <div>
            <p className="knowledge-overline">Lens result</p>
            <h2 id="knowledge-denied-title">This lens returned nothing</h2>
            <p>
              The claims exist, but this Context Profile requires evidence that is not available.
              Binah received no substitute knowledge.
            </p>
          </div>
          <div className="knowledge-denied-counts">
            <div>
              <strong>{selection.included_count + selection.excluded_count}</strong>
              <span>claims evaluated</span>
            </div>
            <div>
              <strong>0</strong>
              <span>sent to Binah</span>
            </div>
            <div>
              <strong>{selection.included_count + selection.excluded_count}</strong>
              <span>kept out</span>
            </div>
          </div>
          <Banner
            tone="warn"
            title="Required source is unavailable"
            message={
              selection.missing_required_sources?.length
                ? selection.missing_required_sources.map(humanize).join(', ')
                : 'The lens denied this read before any claim entered context.'
            }
            dismissible={false}
          />
          <div className="knowledge-actions">
            <Button label="Edit lens" icon="none" onClick={() => onProfile(selectedProfile)} />
            <Button
              label="Show all knowledge"
              variant="secondary"
              icon="none"
              onClick={onClearProfile}
            />
          </div>
          <p className="knowledge-denied-receipt">Recorded · no content disclosed</p>
        </section>
      ) : (
        <>
          {compact ? (
            <ClaimCards claims={claims} onSelect={onSelectClaim} />
          ) : (
            <KnowledgeTable claims={claims} onSelect={onSelectClaim} />
          )}
          <KnowledgePageControls
            pagination={pagination}
            hasPrevious={hasPreviousPage}
            onPrevious={onPreviousPage}
            onNext={onNextPage}
          />
        </>
      )}
    </div>
  );
}
