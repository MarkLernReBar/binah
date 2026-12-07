import { countLabel } from '@/components/countLabels';
import { formatAuthorityLabel } from './CompanyBrainTree';
import { Button, Chip, Input, Toggle } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import {
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
} from 'react';
import { humanize, shortDate } from '../knowledgeFormat';
import {
  aroundAvailable,
  aroundView,
  entryGroup,
  foldedGraphModel,
  GROUP_LABELS,
  legendGroupsForFolded,
  previewGraphModel,
  visibleLibrary,
  WikiGraph,
  type GraphViewState,
  type GroupKind,
} from './WikiGraph';
import {
  historicalRevision,
  documentLinkPages,
  graphCacheKey,
  previewExcerpt,
  uniqueLinks,
  readerHref,
  revisionCompositionKey,
  type PageDestination,
  type ReaderContext,
  type ReaderDocument,
} from './companyBrainReaderState';
import type { LibraryGraphController } from './useCompanyBrainLibraryGraph';
import {
  useCompanyBrainReader,
  type LinkDirection,
  type LinksOperation,
} from './useCompanyBrainReader';
import {
  type CatalogEntry,
  type CatalogPage,
  type LinkPage,
} from './wikiCatalogContracts';
import { LoadingElapsed, useElapsedSeconds } from './wikiLoadingProgress';

/** The graph tab's settings, wired by the panel; absent on page, index and recent tabs. */
export type GraphRailProps = {
  controller: LibraryGraphController;
  view: GraphViewState;
  onView: (next: GraphViewState) => void;
  /** Load the existing `links/` graph of the anchor at this depth (a fresh chain). */
  onAround: (depth: 1 | 2) => void;
  contextDepth: 1 | 2;
  onAuthorityLoss: () => void;
};
/**
 * The canonical Chip at the reference's compact mode-chip size (26px at a fine pointer,
 * 44px through its own touch target at a coarse one), wrapping a long page title inside
 * the rail instead of overflowing it.
 */
const COMPACT_CHIP: CSSProperties = {
  padding: 'var(--rb-space-2xs) var(--rb-space-md)',
  fontSize: 'var(--rb-text-xs)',
  lineHeight: 'var(--rb-leading-sm)',
  whiteSpace: 'normal',
  overflowWrap: 'anywhere',
  textAlign: 'left',
};
const pageAt = (pageKey: string): PageDestination => ({
  kind: 'page',
  pageKey,
  revision: null,
  focusClaim: null,
});

const LINKS_NOUN = {
  incoming: 'backlinks',
  outgoing: 'outgoing links',
  graph: 'local graph',
} as const;
const LINKS_ACTION = {
  incoming: 'Load backlinks',
  outgoing: 'Load outgoing links',
  graph: 'Load local graph',
} as const;
/** What the failed links read says about the links still on screen. */
export function linksFailureClause(operation: LinksOperation): string | undefined {
  if (operation.phase !== 'failed') return undefined;
  return operation.step === 'continuation'
    ? 'more links did not load'
    : `the ${LINKS_NOUN[operation.direction]} did not load`;
}
/** The operation when it is this direction's read, else idle: each read's notice sits by its own control. */
function operationFor(operation: LinksOperation, direction: LinkDirection): LinksOperation {
  return operation.phase !== 'idle' && operation.direction === direction
    ? operation
    : { phase: 'idle' };
}
/**
 * A links read in progress or failed, in the rail beside the page it belongs to. The page
 * stays readable and nothing here is an empty result: a failure names the library's answer
 * and offers the identical request again, at most three times in a row.
 */
function LinksOperationNotice({
  operation,
  onRetry,
  restart,
}: {
  operation: LinksOperation;
  onRetry?: () => void;
  /** The control on screen that starts the read again, when it is not the page tab's button. */
  restart?: string;
}) {
  const seconds = useElapsedSeconds(operation.phase === 'loading');
  if (operation.phase === 'idle') return null;
  const noun = LINKS_NOUN[operation.direction];
  if (operation.phase === 'loading')
    return (
      <p className="rb-type-meta" role="status">
        <LoadingElapsed
          label={operation.step === 'continuation' ? `Loading more ${noun}` : `Loading ${noun}`}
          seconds={seconds}
        />
      </p>
    );
  const cause =
    operation.httpStatus === null
      ? 'the library did not answer'
      : `the library answered HTTP ${operation.httpStatus}`;
  const action =
    restart ??
    (operation.step === 'continuation' ? 'Load more links' : LINKS_ACTION[operation.direction]);
  return (
    <div className="company-brain-error" role="alert">
      <p className="rb-type-body-sm">
        {`The ${noun} could not be loaded: ${cause}.${
          operation.retained ? ' The links loaded before the failure are kept.' : ''
        }${operation.retry ? '' : ` It failed ${operation.attempt} times in a row. Use ${action} to start again.`}`}
      </p>
      {operation.retry && onRetry ? (
        <Button
          label={`Retry ${noun}`}
          size="sm"
          variant="secondary"
          icon="refresh"
          onClick={onRetry}
        />
      ) : null}
    </div>
  );
}

/**
 * One explicit preview read through a second, unmodified reader: the first window only,
 * never a continuation. The panel keys this by scope, graph epoch and subject, so a
 * subject change or any disposal unmounts it and aborts the read.
 */
function GraphPreview({
  scope,
  node,
  controller,
  onAuthorityLoss,
  onOpen,
}: {
  scope: string | null;
  node: CatalogEntry;
  controller: LibraryGraphController;
  onAuthorityLoss: () => void;
  onOpen: (destination: PageDestination) => void;
}) {
  const reader = useCompanyBrainReader(scope);
  const status = reader.state.status;
  const outcomes = useRef({ onAuthorityLoss, invalidate: controller.invalidate });
  outcomes.current = { onAuthorityLoss, invalidate: controller.invalidate };
  useEffect(() => {
    if (status === 'unavailable') outcomes.current.onAuthorityLoss();
    else if (status === 'stale') outcomes.current.invalidate();
  }, [status]);
  const page = reader.state.document?.page ?? null;
  const matches =
    page &&
    page.entry.page_key === node.page_key &&
    page.mode === 'current' &&
    revisionCompositionKey(page.current_revision) === revisionCompositionKey(node.revision);
  return (
    <div className="company-brain-peek-preview">
      {page ? (
        matches ? (
          <p className="company-brain-peek-text">
            {previewExcerpt(page) ?? 'No preview text in the first part of this page.'}
          </p>
        ) : (
          <>
            <p role="status">This page changed after the graph loaded.</p>
            <Button label="Reload graph" size="sm" icon="refresh" onClick={controller.reload} />
          </>
        )
      ) : status === 'opening' ? (
        <p role="status">Reading the first part of this page.</p>
      ) : (
        <>
          {status === 'limited' ||
          status === 'unreadable' ||
          status === 'error' ||
          status === 'cancelled' ? (
            <p role="status">{reader.state.message}</p>
          ) : null}
          <Button
            label="Show preview"
            size="sm"
            variant="secondary"
            icon="none"
            onClick={() => void reader.open(pageAt(node.page_key))}
          />
        </>
      )}
      <Button
        label="Open page"
        size="sm"
        variant="secondary"
        icon="arrow-right"
        onClick={() => onOpen(pageAt(node.page_key))}
      />
    </div>
  );
}

function GraphSettings({
  scope,
  graph,
  anchor,
  context,
  library,
  linksOperation,
  onRetryLinks,
  onOpen,
}: {
  scope: string | null;
  graph: GraphRailProps;
  anchor: ReaderDocument | null;
  context: ReaderContext | null;
  /** The library the panel has already read; the graph read may not have answered yet. */
  library: CatalogPage | null;
  linksOperation: LinksOperation;
  onRetryLinks?: () => void;
  onOpen: (destination: PageDestination) => void;
}) {
  const zone = useDisplayTimeZone();
  const { controller, view, onView } = graph;
  const state = controller.state;
  const partial = state.status !== 'complete';
  const loaded = partial ? ' loaded' : '';
  const reason = aroundAvailable(anchor);
  const anchorKey = anchor?.page.entry.page_key ?? null;
  const [focusIndex, setFocusIndex] = useState(0);
  const list = useRef<HTMLUListElement>(null);
  /**
   * The graph's own chain has not produced a page yet, so the pages the library lists are
   * the only page set this rail can honestly name. Without this the rail answered "No
   * loaded page matches" next to a library list holding pages, and every count read zero.
   */
  const libraryEntries = library?.entries ?? [];
  const foldedModel =
    state.nodes.length === 0 && state.preview?.groups?.length
      ? previewGraphModel(state.preview)
      : null;
  const pending = state.nodes.length === 0 && !foldedModel && libraryEntries.length > 0;
  const known = pending || foldedModel ? libraryEntries : state.nodes;
  const needsHome = known.filter(node => node.classification.filing.state === 'needs_home').length;
  // GROUP_LABELS is the declared group set; it has no `company` key, so a legacy
  // wire value cannot open a second group beside Accounts.
  const groups = foldedModel
    ? legendGroupsForFolded(foldedModel).map(group => ({
        type: group.key as GroupKind,
        count: group.count,
      }))
    : (Object.keys(GROUP_LABELS) as GroupKind[])
        .map(type => ({
          type,
          count: known.filter(node => entryGroup(node) === type).length,
        }))
        .filter(group => group.count > 0);
  const query = view.highlight.trim().toLowerCase();
  // The keyboard list holds exactly what the canvas draws: the Around entries in Around
  // mode, otherwise every visible loaded node -- or, until the graph read answers, every
  // visible page of the library it has not drawn yet.
  const drawn =
    aroundView(anchor, context, graph.contextDepth, state, view)?.model.nodes ??
    (foldedModel
      ? foldedGraphModel(foldedModel, state, view.hidden).nodes.filter(node => !node.group)
      : visibleLibrary(pending ? { nodes: libraryEntries, edges: [] } : state, view).nodes.map(
          node => ({
            subjectKey: node.page_key,
            displayName: node.title,
            kind: entryGroup(node),
          })
        ));
  const pages = drawn.filter(node => !query || node.displayName.toLowerCase().includes(query));
  const subjectKey = view.subject ?? anchorKey;
  const subject = known.find(node => node.page_key === subjectKey) ?? null;
  const previewSubject =
    !subject && foldedModel
      ? (drawn.find(node => node.subjectKey === subjectKey) ?? null)
      : null;
  const incident = subject
    ? state.edges.filter(
        edge =>
          edge.source_page_key === subject.page_key || edge.target_page_key === subject.page_key
      )
    : [];
  const factual = incident.filter(edge => edge.origin === 'accepted_relationship').length;
  function around(depth: 1 | 2) {
    onView({ ...view, mode: 'around', depth });
    if (!(context?.latest.direction === 'graph' && graph.contextDepth === depth))
      graph.onAround(depth);
  }
  function move(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const last = pages.length - 1;
    const next =
      event.key === 'ArrowDown'
        ? Math.min(last, index + 1)
        : event.key === 'ArrowUp'
          ? Math.max(0, index - 1)
          : event.key === 'Home'
            ? 0
            : event.key === 'End'
              ? last
              : null;
    if (next === null) return;
    event.preventDefault();
    setFocusIndex(next);
    list.current?.querySelectorAll<HTMLButtonElement>('button')[next]?.focus();
  }
  const heading = (title: string) => (
    <h2 className="company-brain-rail-section rb-type-reader-rail-heading">{title}</h2>
  );
  return (
    <>
      {pending ? (
        <p className="rb-type-meta" role="status">
          {`The graph read has not loaded a page yet. Showing the ${
            libraryEntries.length === 1 ? 'page' : `${libraryEntries.length} pages`
          } the library lists.`}
        </p>
      ) : null}
      <section className="company-brain-rail-block">
        {heading('Filters')}
        <Input
          aria-label="Highlight pages"
          placeholder="Highlight pages"
          icon="search"
          value={view.highlight}
          onChange={event => onView({ ...view, highlight: event.currentTarget.value })}
        />
        <label className="company-brain-graph-toggle">
          <Toggle
            size="compact"
            label="Labels"
            on={view.labels}
            onToggle={() => onView({ ...view, labels: !view.labels })}
          />
          <span className="company-brain-graph-toggle-text" aria-hidden="true">
            Labels
          </span>
        </label>
        <label className="company-brain-graph-toggle">
          <Toggle
            size="compact"
            label={`Pages that need a home, ${needsHome}${loaded}`}
            on={view.needsHome}
            onToggle={() => onView({ ...view, needsHome: !view.needsHome })}
          />
          <span className="company-brain-graph-toggle-text" aria-hidden="true">
            Pages that need a home
          </span>
          <span className="company-brain-graph-num" aria-hidden="true">
            {needsHome}
            {loaded}
          </span>
        </label>
      </section>
      <section className="company-brain-rail-block">
        {heading('Mode')}
        <div className="company-brain-graph-chips">
          <Chip
            label="Whole brain"
            style={COMPACT_CHIP}
            selected={view.mode === 'whole'}
            onClick={() => onView({ ...view, mode: 'whole' })}
          />
          <Chip
            label={anchor ? `Around ${anchor.page.entry.title}` : 'Around a page'}
            style={COMPACT_CHIP}
            selected={view.mode === 'around' && !reason}
            disabled={Boolean(reason)}
            disabledReason={reason}
            onClick={() => around(view.depth)}
          />
        </div>
        {reason ? <p className="rb-type-meta">{reason}</p> : null}
        {view.mode === 'around' && !reason ? (
          <LinksOperationNotice
            operation={operationFor(linksOperation, 'graph')}
            onRetry={onRetryLinks}
            restart={`Depth ${view.depth}`}
          />
        ) : null}
        {view.mode === 'around' && !reason ? (
          <div className="company-brain-graph-chips">
            {([1, 2] as const).map(depth => (
              <Chip
                key={depth}
                label={`Depth ${depth}`}
                style={COMPACT_CHIP}
                selected={view.depth === depth}
                onClick={() => around(depth)}
              />
            ))}
          </div>
        ) : null}
      </section>
      <section className="company-brain-rail-block">
        {heading('Groups')}
        {groups.length ? (
          groups.map(group => {
            const hidden = view.hidden.includes(group.type);
            return (
              <Button
                key={group.type}
                layout="unstyled"
                className="company-brain-group rb-focus-ring rb-touch-target"
                aria-pressed={!hidden}
                onClick={() =>
                  onView({
                    ...view,
                    hidden: hidden
                      ? view.hidden.filter(type => type !== group.type)
                      : [...view.hidden, group.type],
                  })
                }
              >
                <i className={`company-brain-group-dot is-${group.type}`} aria-hidden="true" />
                <span>{GROUP_LABELS[group.type]}</span>{' '}
                <span className="company-brain-graph-num">
                  {group.count}
                  {loaded}
                </span>
              </Button>
            );
          })
        ) : (
          <p className="rb-type-meta">No pages loaded yet.</p>
        )}
      </section>
      <section className="company-brain-rail-block company-brain-peek">
        {heading('Page under the cursor')}
        {subject ? (
          <>
            <p className="company-brain-peek-title">
              <i
                className={`company-brain-group-dot is-${entryGroup(subject)}`}
                aria-hidden="true"
              />
              <strong>{subject.title}</strong>
            </p>
            <p className="rb-type-meta">
              {[
                GROUP_LABELS[entryGroup(subject)],
                formatAuthorityLabel(subject.eligibility.authority_label),
                subject.classification.filing.state === 'needs_home' ? 'Needs a home' : null,
                subject.updated_at ? `Updated ${shortDate(subject.updated_at, zone)}` : null,
                subject.as_of ? `As of ${shortDate(subject.as_of, zone)}` : null,
              ]
                .filter(Boolean)
                .join(' · ')}
            </p>
            <p className="rb-type-meta">
              {factual} cited factual relationships · {incident.length - factual} page mentions
              {loaded}
            </p>
            <GraphPreview
              key={`${scope}:${state.epoch}:${subject.page_key}`}
              scope={scope}
              node={subject}
              controller={controller}
              onAuthorityLoss={graph.onAuthorityLoss}
              onOpen={onOpen}
            />
          </>
        ) : previewSubject ? (
          <>
            <p className="company-brain-peek-title">
              <i
                className={`company-brain-group-dot is-${previewSubject.kind}`}
                aria-hidden="true"
              />
              <strong>{previewSubject.displayName}</strong>
            </p>
            <p className="rb-type-meta">{GROUP_LABELS[previewSubject.kind as GroupKind]}</p>
            <div className="company-brain-peek-preview">
              <Button
                label="Open page"
                size="sm"
                variant="secondary"
                icon="arrow-right"
                onClick={() => onOpen(pageAt(previewSubject.subjectKey))}
              />
            </div>
          </>
        ) : (
          <p className="rb-type-meta">Hover a page in the graph, or focus one in the list below.</p>
        )}
      </section>
      <section className="company-brain-rail-block">
        {heading(pending ? 'Pages in the library list' : 'Pages in the graph')}
        <ul
          ref={list}
          className="company-brain-graph-pages"
          aria-label={pending ? 'Pages in the library list' : 'Pages in the graph'}
        >
          {pages.map((node, index) => (
            <li key={node.subjectKey}>
              <Button
                layout="unstyled"
                className="company-brain-tree-page rb-type-reader-row rb-focus-ring rb-touch-target"
                tabIndex={index === Math.min(focusIndex, pages.length - 1) ? 0 : -1}
                aria-current={node.subjectKey === subjectKey ? 'true' : undefined}
                onFocus={() => {
                  setFocusIndex(index);
                  if (node.subjectKey !== view.subject)
                    onView({ ...view, subject: node.subjectKey });
                }}
                onKeyDown={event => move(event, index)}
                onClick={() => onOpen(pageAt(node.subjectKey))}
              >
                <i className={`company-brain-group-dot is-${node.kind}`} aria-hidden="true" />
                {node.displayName}
              </Button>
            </li>
          ))}
        </ul>
        {!pages.length ? (
          <p className="rb-type-meta">
            {pending ? 'No library page matches the highlight yet.' : 'No loaded page matches.'}
          </p>
        ) : null}
      </section>
    </>
  );
}

export function CompanyBrainContextRail({
  document,
  context,
  busy,
  onLoad,
  onOpen,
  onClose,
  scope = null,
  graph,
  library = null,
  showGraphSettings = false,
  onShowGraph,
  drawerOpen = false,
  linksOperation = { phase: 'idle' },
  onRetryLinks,
  pageNeighbors = null,
}: {
  document: ReaderDocument | null;
  context: ReaderContext | null;
  busy: boolean;
  onLoad: (direction: 'incoming' | 'outgoing' | 'graph', more?: boolean) => void;
  onOpen: (destination: PageDestination) => void;
  onClose: () => void;
  scope?: string | null;
  graph?: GraphRailProps;
  /** The library the panel has read; the graph settings answer from it until the graph does. */
  library?: CatalogPage | null;
  /** On the graph tab the rail shows Graph settings instead of Links. */
  showGraphSettings?: boolean;
  /** Activates the graph tab; with `graph`, a page rail offers Open in graph. */
  onShowGraph?: () => void;
  drawerOpen?: boolean;
  /** The links read in progress or failed; its failure shows here, not in the page centre. */
  linksOperation?: LinksOperation;
  /** Repeats the identical failed links request. */
  onRetryLinks?: () => void;
  /**
   * This page's own connections, read page-scoped by the panel. The rail stays
   * presentational: the read owns its own fetch, refusal and retry, and only the panel
   * knows which page the reader has open.
   */
  pageNeighbors?: ReactNode;
}) {
  const title = useRef<HTMLElement>(null);
  const settings = showGraphSettings ? graph : undefined;
  function openInGraph() {
    if (!graph || !onShowGraph) return;
    const around = !aroundAvailable(document);
    graph.onView({ ...graph.view, mode: around ? 'around' : 'whole', subject: null });
    onShowGraph();
    if (
      around &&
      !(context?.latest.direction === 'graph' && graph.contextDepth === graph.view.depth)
    )
      graph.onAround(graph.view.depth);
  }
  useEffect(() => {
    if (drawerOpen) title.current?.focus();
  }, [drawerOpen]);
  const pages = documentLinkPages(document);
  const outgoing = uniqueLinks(pages.flatMap(page => page.links));
  function links(page: LinkPage | null) {
    const rows = page ? uniqueLinks(context?.pages.flatMap(item => item.links) ?? []) : outgoing;
    return (
      <ul>
        {rows.map((link, index) => {
          const incoming = page?.direction === 'incoming';
          const target = incoming ? link.source_page_key : link.target_page_key;
          const revision = incoming ? link.source_revision : link.target_revision;
          const destination: PageDestination | null =
            target && link.resolution === 'resolved'
              ? {
                  kind: 'page',
                  pageKey: target,
                  revision: historicalRevision(revision),
                  focusClaim: null,
                }
              : null;
          return (
            <li key={index}>
              {destination ? (
                <a
                  href={readerHref(destination)}
                  onClick={event => {
                    if (!event.ctrlKey && !event.metaKey && !event.shiftKey) {
                      event.preventDefault();
                      onOpen(destination);
                    }
                  }}
                >
                  {incoming ? 'Open source page' : link.anchor_text || 'Open linked page'}
                </a>
              ) : (
                <span>{link.anchor_text || 'Unavailable link'}</span>
              )}
              <small>
                {humanize(link.relationship_type ?? 'Page mention')}
                {link.context_excerpt ? ` · ${link.context_excerpt}` : ''}
              </small>
            </li>
          );
        })}
      </ul>
    );
  }
  return (
    <aside
      className={`company-brain-context${!settings && document ? ' has-page-links' : ''}`}
      aria-label={settings ? 'Graph settings' : 'Links'}
    >
      <div className="company-brain-panel-heading">
        <strong className="rb-type-reader-rail-heading" ref={title} tabIndex={-1}>
          {settings ? 'Graph settings' : 'Links'}
        </strong>
        {/* Close exists only in the narrow drawer; a CSS rule cannot hide the Button's own
            inline display at desktop width. */}
        {drawerOpen ? (
          <Button
            label={settings ? 'Close graph settings' : 'Close links'}
            className="company-brain-panel-close"
            size="sm"
            variant="ghost"
            icon="none"
            onClick={onClose}
          />
        ) : null}
      </div>
      {settings ? (
        <GraphSettings
          scope={scope}
          graph={settings}
          anchor={document}
          context={context}
          library={library}
          linksOperation={linksOperation}
          onRetryLinks={onRetryLinks}
          onOpen={onOpen}
        />
      ) : document ? (
        <>
          <WikiGraph
            small
            graphKey={graphCacheKey(
              scope,
              'local',
              document.page.entry.page_key,
              revisionCompositionKey(document.page.displayed_revision)
            )}
            selectedKey={document.page.entry.page_key}
            entries={[document.page.entry]}
            pages={context?.latest.direction === 'graph' ? context.pages : pages}
            loadFailure={linksFailureClause(linksOperation)}
            onOpen={onOpen}
          />
          <div className="company-brain-actions">
            <Button
              label="Load local graph"
              size="sm"
              variant="secondary"
              icon="none"
              disabled={busy}
              onClick={() => onLoad('graph')}
            />
            {graph && onShowGraph ? (
              <Button
                label="Open in graph"
                size="sm"
                variant="ghost"
                icon="none"
                onClick={openInGraph}
              />
            ) : null}
          </div>
          <LinksOperationNotice
            operation={operationFor(linksOperation, 'graph')}
            onRetry={onRetryLinks}
          />
          {pageNeighbors}
          <h2 className="rb-type-reader-section">Outgoing links</h2>
          <p className="rb-type-meta">
            Links for loaded content · {countLabel(document.windows.length, 'window')}
          </p>
          {links(null)}
          {!outgoing.length ? (
            <p className="rb-type-body-sm">
              {document.page.content_window.complete &&
              pages.every(page => page.pagination.complete)
                ? 'No outgoing links recorded.'
                : 'No outgoing links in the loaded window.'}
            </p>
          ) : null}
          {pages.some(page => !page.pagination.complete) ? (
            <Button
              label="Load outgoing links"
              size="sm"
              variant="secondary"
              icon="none"
              disabled={busy}
              onClick={() => onLoad('outgoing')}
            />
          ) : null}
          <LinksOperationNotice
            operation={operationFor(linksOperation, 'outgoing')}
            onRetry={onRetryLinks}
          />
          <h2 className="rb-type-reader-section">Backlinks</h2>
          <Button
            label="Load backlinks"
            size="sm"
            variant="secondary"
            icon="none"
            disabled={busy}
            onClick={() => onLoad('incoming')}
          />
          <LinksOperationNotice
            operation={operationFor(linksOperation, 'incoming')}
            onRetry={onRetryLinks}
          />
          {context ? (
            <section
              aria-label={
                context.latest.direction === 'incoming' ? 'Recorded backlinks' : 'Requested links'
              }
            >
              {context.latest.history_availability !== 'available' ? (
                <p>The historical graph was not recorded.</p>
              ) : (
                <>
                  {context.latest.direction !== 'outgoing' ? links(context.latest) : null}
                  {!context.pages.some(page => page.links.length) ? (
                    <p>
                      {context.latest.pagination.complete
                        ? 'No links recorded in this scope.'
                        : 'No links in this window; more remain to check.'}
                    </p>
                  ) : null}
                  {!context.latest.pagination.complete ? (
                    <Button
                      label="Load more links"
                      icon="none"
                      variant="secondary"
                      size="sm"
                      disabled={busy}
                      onClick={() => onLoad(context.latest.direction, true)}
                    />
                  ) : null}
                </>
              )}
            </section>
          ) : (
            <p className="rb-type-meta">Load the recorded links for this exact revision.</p>
          )}
        </>
      ) : (
        <p className="rb-type-body-sm">Open a page to read its recorded connections.</p>
      )}
    </aside>
  );
}
