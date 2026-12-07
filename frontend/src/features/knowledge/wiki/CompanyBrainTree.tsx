import { useEffect, useRef, type Ref } from 'react';
import { Button, DcIcon, Input, Select } from '@/design-system';
import { formatFolderLabel, humanize } from '../knowledgeFormat';
import type { ReaderDestination } from './companyBrainReaderState';
import {
  filterCatalogMetadata,
  type CatalogEntry,
  type CatalogPage,
  type CatalogQuery,
} from './wikiCatalogContracts';
import { LoadingElapsed, useElapsedSeconds } from './wikiLoadingProgress';
import { entryGroup, BRAIN_GROUP_KINDS, GROUP_LABELS } from './WikiGraph';
import {
  LibrarySearchResults,
  searchedLabel,
  type LibrarySearchState,
} from './LibrarySearchResults';

/**
 * The group an entry lists under.
 *
 * A page whose type carries a filing group lists there, before the folder and needs-a-home
 * branches: the backend files a typed page by its page type, so a folder must never hide it
 * from the group the rail, the legend and the reader name. An organization lists under its
 * role group, from the same resolver the rail and the graph use; every other class keeps its
 * type name.
 */
function treeGroup(entry: CatalogEntry): string {
  const type = entry.classification.type;
  const brain = entry.classification.brain_type;
  if (brain) return GROUP_LABELS[entryGroup(entry)];
  if (type === 'account' || type === 'company') return GROUP_LABELS[entryGroup(entry)];
  const filing = entry.classification.filing;
  if (filing.state === 'needs_home') return 'Needs a home';
  if (filing.basis === 'native_folder' && filing.folder) return formatFolderLabel(filing.folder);
  return humanize(type);
}
/**
 * The groups the tree shows: the six filing groups first, in Mark's fixed order, then every
 * other group in the order its first page appears — so a legacy-only library renders exactly
 * as it always has and a typed page cannot reorder today's groups.
 */
function orderedGroups(entries: ReadonlyArray<CatalogEntry>): Array<[string, CatalogEntry[]]> {
  const byGroup = new Map<string, CatalogEntry[]>();
  for (const entry of entries) {
    const group = treeGroup(entry);
    byGroup.set(group, [...(byGroup.get(group) ?? []), entry]);
  }
  const typed = BRAIN_GROUP_KINDS.map(kind => GROUP_LABELS[kind]);
  return [
    ...typed.flatMap((label): Array<[string, CatalogEntry[]]> => {
      const rows = byGroup.get(label);
      return rows ? [[label, rows]] : [];
    }),
    ...[...byGroup].filter(([label]) => !typed.includes(label)),
  ];
}
/** Operator-facing authority label: rewrites internal `native brain` / snake_case tokens while preserving already-human labels like `Recorded knowledge`. */
export function formatAuthorityLabel(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return trimmed;
  const normalized = trimmed.toLowerCase().replace(/[\s-]+/g, '_');
  if (normalized === 'native_brain') return 'Company Brain';
  if (normalized === 'accepted_claims') return 'Accepted claims';
  if (normalized === 'authored_article') return 'Authored article';
  if (normalized === 'governed_document') return 'Governed document';
  if (normalized === 'derived_view') return 'Summary';
  return trimmed;
}

/** The label a tree row carries: the page type when there is one, else the authority. */
function rowLabel(entry: CatalogEntry): string {
  return entry.classification.brain_type?.label ?? formatAuthorityLabel(entry.eligibility.authority_label);
}

function pageCount(count: number): string {
  return `${count} authorized ${count === 1 ? 'page' : 'pages'}`;
}
/**
 * A read the server cut to the most recent revisions of a large organization. Its entries are
 * that window, not the library, so it never states an exact count, even when its scan completed.
 * A null `recent_window` is the unwindowed case the backend serializes for a full read.
 */
export function isWindowedRead(catalog: CatalogPage): boolean {
  return (
    catalog.answer_bound?.recent_window != null ||
    catalog.answer_bound?.entries_stop === 'recent_window_exhausted'
  );
}

/**
 * What the tree can honestly say about the whole library.
 *
 * A finished catalog chain IS the whole matching library, so the listed entries are the
 * count — that is what keeps the footer agreeing with the list beside it instead of
 * reading "count not yet measured" next to a page the reader can already open. While the
 * chain is still open, a measured count is reported and otherwise the entries are stated
 * as a loaded-so-far figure, never as the library total.
 */
export function libraryCountLabel(catalog: CatalogPage | null): string {
  if (!catalog) return 'Library count not yet measured';
  const loaded = catalog.entries.length;
  if (catalog.pagination.complete && !isWindowedRead(catalog)) return pageCount(loaded);
  if (catalog.counts.counts_complete && catalog.counts.library_pages !== null)
    return pageCount(catalog.counts.library_pages);
  return loaded ? `${pageCount(loaded)} loaded so far` : 'Library count not yet measured';
}

export function CompanyBrainTree({
  catalog,
  query,
  search,
  onSearch,
  collapsed,
  onCollapsed,
  busy,
  error,
  selectedKey,
  view,
  onQuery,
  onContinue,
  onContinueFacets,
  onOpen,
  onCreate,
  createRef,
  onClose,
  onSubmitSearch,
  librarySearch,
  population,
}: {
  catalog: CatalogPage | null;
  population?: readonly CatalogEntry[];
  query: CatalogQuery;
  search: string;
  onSearch: (search: string) => void;
  collapsed: string[];
  onCollapsed: (groups: string[]) => void;
  busy: boolean;
  error: string;
  selectedKey?: string;
  view?: ReaderDestination['kind'];
  onQuery: (query: CatalogQuery) => void;
  onContinue: () => void;
  onContinueFacets: () => void;
  onOpen: (destination: ReaderDestination, newTab?: boolean) => void;
  /** Present only when the reader may create a page; opens the existing editor. */
  onCreate?: () => void;
  /** The header Create page action, so focus can return to it after Cancel. */
  createRef?: Ref<HTMLButtonElement>;
  onClose: () => void;
  /** Enter's ask: run the whole-library search now instead of waiting for the settle timer. */
  onSubmitSearch?: () => void;
  /** The whole-library search for the text in the box. While it answers, it replaces the loaded window. */
  librarySearch?: LibrarySearchState | null;
}) {
  const elapsed = useElapsedSeconds(busy);
  const searching = Boolean(search.trim()) && Boolean(librarySearch);
  // Reload unmounts its own alert when the read starts, so once a reload it asked for finishes,
  // focus goes to the alert if it failed again, else to the footer status that stays mounted.
  const reloadRequested = useRef(false);
  const alertRegion = useRef<HTMLDivElement>(null);
  const footerStatus = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (busy || !reloadRequested.current) return;
    reloadRequested.current = false;
    // Focus moves only where a removed control's focus falls; if the reader has moved on, leave it.
    const active = window.document.activeElement;
    if (active && active !== window.document.body) return;
    if (error) alertRegion.current?.focus();
    else footerStatus.current?.focus();
  }, [busy, error]);
  const entries = population ? filterCatalogMetadata(population, query) : (catalog?.entries ?? []);
  const groups = orderedGroups(entries);
  const folders = [
    ...new Set(
      entries.flatMap(entry => {
        const filing = entry.classification.filing;
        return filing.basis === 'native_folder' && filing.folder ? [filing.folder] : [];
      })
    ),
  ];
  const applied = [
    query.classification
      ? (catalog?.facets.classifications.find(row => row.key === query.classification)?.label ??
        humanize(query.classification))
      : null,
    query.authority
      ? formatAuthorityLabel(
          catalog?.facets.authorities.find(row => row.key === query.authority)?.label ??
            humanize(query.authority)
        )
      : null,
    query.filing === 'needs_home' ? 'Needs a home' : null,
    query.folder ? formatFolderLabel(query.folder) : null,
  ].filter((label): label is string => Boolean(label));
  const viewRow = (kind: 'index' | 'recent', label: string) => (
    <li>
      <Button
        layout="unstyled"
        className="company-brain-tree-page rb-type-reader-row rb-focus-ring rb-touch-target"
        aria-current={view === kind ? 'page' : undefined}
        onClick={() => onOpen({ kind })}
      >
        {label}
      </Button>
    </li>
  );
  return (
    <aside className="company-brain-tree" aria-label="Pages">
      <div className="company-brain-panel-heading">
        <strong className="rb-type-title-sm">Library</strong>
        <div className="company-brain-tree-actions">
          <Button
            layout="unstyled"
            className="company-brain-tree-action rb-focus-ring rb-touch-target"
            aria-label="Graph view"
            title="Graph view"
            aria-current={view === 'graph' ? 'page' : undefined}
            onClick={() => onOpen({ kind: 'graph' })}
          >
            <DcIcon name="layers" size={15} />
          </Button>
          {onCreate ? (
            <Button
              layout="unstyled"
              className="company-brain-tree-action rb-focus-ring rb-touch-target"
              ref={createRef}
              aria-label="Create page"
              title="Create page"
              onClick={onCreate}
            >
              <DcIcon name="plus" size={15} />
            </Button>
          ) : null}
          <Button
            layout="unstyled"
            className="company-brain-tree-action company-brain-panel-close rb-focus-ring rb-touch-target"
            aria-label="Close pages"
            title="Close pages"
            onClick={onClose}
          >
            <DcIcon name="x" size={15} />
          </Button>
        </div>
      </div>
      <form
        role="search"
        aria-label="Library search"
        className="company-brain-search"
        onSubmit={event => {
          // Enter asks the whole-library search immediately; the windowed catalog read is
          // never reached from the search box, whatever the reader presses.
          event.preventDefault();
          onSubmitSearch?.();
        }}
      >
        <Input
          type="search"
          icon="search"
          maxLength={200}
          enterKeyHint="search"
          style={{ height: 'var(--company-brain-search-height)' }}
          aria-label="Search the whole library"
          placeholder="Search the whole library"
          value={search}
          onChange={event => onSearch(event.currentTarget.value)}
        />
      </form>
      {searching ? null : (
        <details className="company-brain-filters">
          <summary className="company-brain-filters-summary rb-type-reader-row rb-focus-ring">
            <span className="company-brain-disclosure-icon" aria-hidden="true">
              <DcIcon name="chevron-right" size={13} />
            </span>
            Filters
            {applied.length ? (
              <span className="company-brain-filters-applied" title={applied.join(', ')}>
                <span className="company-brain-tree-count">{applied.length} applied</span>
                <span className="company-brain-filters-names">{applied.join(', ')}</span>
              </span>
            ) : null}
          </summary>
          <div className="company-brain-filters-body">
            <Select
              aria-label="Page type"
              value={query.classification ?? ''}
              options={[
                { label: 'All page types', value: '' },
                ...(catalog?.facets.classifications ?? []).map(row => ({
                  label: row.label,
                  value: row.key,
                })),
              ]}
              onChange={value =>
                onQuery({
                  ...query,
                  classification: value ? (value as CatalogQuery['classification']) : null,
                })
              }
            />
            <Select
              aria-label="Content authority"
              value={query.authority ?? ''}
              options={[
                { label: 'All content authorities', value: '' },
                ...(catalog?.facets.authorities ?? []).map(row => ({
                  label: formatAuthorityLabel(row.label),
                  value: row.key,
                })),
              ]}
              onChange={value =>
                onQuery({
                  ...query,
                  authority: value ? (value as CatalogQuery['authority']) : null,
                })
              }
            />
            <div className="company-brain-filters-actions">
              <Button
                label="Needs a home"
                variant={query.filing === 'needs_home' ? 'primary' : 'ghost'}
                size="sm"
                icon="none"
                aria-pressed={query.filing === 'needs_home'}
                onClick={() =>
                  onQuery({
                    ...query,
                    filing: query.filing === 'needs_home' ? null : 'needs_home',
                    folder: null,
                  })
                }
              />
              {folders.map(folder => (
                <Button
                  key={folder}
                  label={`Filter ${formatFolderLabel(folder)}`}
                  size="sm"
                  variant={query.folder === folder ? 'primary' : 'ghost'}
                  icon="none"
                  aria-pressed={query.folder === folder}
                  onClick={() => onQuery({ ...query, filing: 'native_folder', folder })}
                />
              ))}
              {query.folder ? (
                <Button
                  label="Show all folders"
                  size="sm"
                  variant="ghost"
                  icon="none"
                  onClick={() => onQuery({ ...query, filing: null, folder: null })}
                />
              ) : null}
              {applied.length ? (
                <Button
                  label="Clear filters"
                  size="sm"
                  variant="secondary"
                  icon="none"
                  onClick={() =>
                    onQuery({
                      ...query,
                      classification: null,
                      authority: null,
                      filing: null,
                      folder: null,
                    })
                  }
                />
              ) : null}
            </div>
          </div>
        </details>
      )}
      {error ? (
        <div className="company-brain-error" role="alert" tabIndex={-1} ref={alertRegion}>
          <p className="rb-type-body-sm">{error}</p>
          <Button
            label="Reload library"
            size="sm"
            variant="secondary"
            icon="refresh"
            onClick={() => {
              reloadRequested.current = true;
              onQuery(query);
            }}
          />
        </div>
      ) : null}
      <div className="company-brain-tree-scroll">
        <nav aria-label="Library views">
          <ul>
            {viewRow('index', 'Brain index')}
            {viewRow('recent', 'Recent changes')}
          </ul>
        </nav>
        {searching && librarySearch ? (
          <LibrarySearchResults
            state={librarySearch}
            typed={search}
            selectedKey={selectedKey}
            onOpen={onOpen}
          />
        ) : null}
        {searching
          ? null
          : [...groups].map(([group, entries]) => (
              <details
                key={group}
                open={!collapsed.includes(group)}
                onToggle={event => {
                  const closed = !event.currentTarget.open;
                  if (closed !== collapsed.includes(group))
                    onCollapsed(
                      closed ? [...collapsed, group] : collapsed.filter(item => item !== group)
                    );
                }}
              >
                <summary className="company-brain-tree-group rb-type-reader-tab rb-focus-ring">
                  <span className="company-brain-disclosure-icon" aria-hidden="true">
                    <DcIcon name="chevron-right" size={13} />
                  </span>
                  {group}
                  <span className="company-brain-tree-count rb-type-meta">
                    {entries.length} loaded
                  </span>
                </summary>
                <ul>
                  {entries.map(entry => (
                    <li key={entry.page_key}>
                      <Button
                        layout="unstyled"
                        className="company-brain-tree-page rb-type-reader-row rb-focus-ring"
                        aria-current={selectedKey === entry.page_key ? 'page' : undefined}
                        onClick={event =>
                          onOpen(
                            {
                              kind: 'page',
                              pageKey: entry.page_key,
                              revision: null,
                              focusClaim: null,
                            },
                            event.metaKey || event.ctrlKey
                          )
                        }
                      >
                        <span className="company-brain-tree-page-title" title={entry.title}>
                          {entry.title}
                        </span>
                        <small>{rowLabel(entry)}</small>
                      </Button>
                    </li>
                  ))}
                </ul>
              </details>
            ))}
        {!searching && catalog && !entries.length ? (
          <p className="company-brain-tree-empty rb-type-body-sm">
            {catalog.pagination.complete
              ? 'No authorized pages match this search.'
              : 'No matches in this window. Load more pages to look further.'}
          </p>
        ) : null}
        {!population &&
        !searching &&
        catalog &&
        (!catalog.pagination.complete || !catalog.facets.complete) ? (
          <div className="company-brain-tree-continue">
            {!catalog.pagination.complete ? (
              <Button
                label="Load more pages"
                variant="secondary"
                size="sm"
                icon="none"
                disabled={busy}
                onClick={onContinue}
              />
            ) : null}
            {!catalog.facets.complete ? (
              <Button
                label="Continue counts and filters"
                variant="secondary"
                size="sm"
                icon="none"
                disabled={busy}
                onClick={onContinueFacets}
              />
            ) : null}
          </div>
        ) : null}
      </div>
      <footer className="company-brain-tree-footer">
        <p className="rb-type-meta" role="status" tabIndex={-1} ref={footerStatus}>
          {searching && librarySearch ? (
            librarySearch.result ? (
              searchedLabel(librarySearch.result, librarySearch.status === 'loading')
            ) : librarySearch.status === 'error' ? (
              'The search did not finish.'
            ) : (
              'Searching the whole library…'
            )
          ) : busy ? (
            <LoadingElapsed label="Loading the library" seconds={elapsed} />
          ) : population ? (
            pageCount(entries.length)
          ) : (
            libraryCountLabel(catalog)
          )}
        </p>
      </footer>
    </aside>
  );
}
