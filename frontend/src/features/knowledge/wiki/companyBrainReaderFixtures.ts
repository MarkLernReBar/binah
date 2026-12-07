import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { createElement, type PropsWithChildren } from 'react';
import { MemoryRouter } from 'react-router-dom';
import {
  catalogPageSchema,
  historyPageSchema,
  type HistoryPage,
  linkPageSchema,
  pageReadBindingSchema,
  type BrainBehaviour,
  type BrainGroup,
  type Link,
  type LinkPage,
  type PageReadState,
  readerPageSchema,
  type CatalogEntry,
  type CatalogPage,
  type CollectionReadState,
  type ReaderPage,
  type ReaderResult,
  type RevisionRef,
} from './wikiCatalogContracts';
import { librarySearchSchema, type LibrarySearch } from './wikiLibrarySearchContracts';
import type {
  LibraryEdge,
  LibraryGraphPage,
  LibraryGraphReadState,
} from './wikiLibraryGraphContracts';
import type { GraphPreview, GraphPreviewGroup } from './wikiGraphPreviewContracts';

export const FIXTURE_ID = '11111111-1111-4111-8111-111111111111';
export const FIXTURE_ID2 = '22222222-2222-4222-8222-222222222222';
export const FIXTURE_DATE = '2026-10-11T12:00:00Z';
export function collectionState(
  purpose: CollectionReadState['purpose'] = 'catalog'
): CollectionReadState {
  return {
    version: 'company_brain_read.v2',
    scope_token: `private-${purpose}`,
    library_fingerprint: 'library-1',
    observed_at: FIXTURE_DATE,
    kind: 'collection',
    purpose,
    query_hash: `query-${purpose}`,
  };
}
export function readerFixture(
  options: {
    pageKey?: string;
    title?: string;
    text?: string;
    index?: number;
    start?: number;
    complete?: boolean;
    revision?: RevisionRef;
    historical?: boolean;
  } = {}
): ReaderPage {
  const pageKey = options.pageKey ?? 'article:company';
  const revision = options.revision ?? {
    kind: 'article',
    subject_key: pageKey,
    revision_number: 1,
  };
  const index = options.index ?? 0;
  const complete = options.complete ?? true;
  const text = options.text ?? 'We help companies work together.';
  const start = options.start ?? 0;
  const content: ReaderPage['content'] =
    revision.kind === 'native' || revision.kind === 'native_unversioned'
      ? {
          kind: 'native_brain',
          markdown: text,
          markdown_span: { start, end: start + [...text].length, complete },
          claims: [],
          revision_reason: null,
        }
      : revision.kind === 'accepted_claim' || revision.kind === 'accepted_set'
        ? {
            kind: 'accepted_claims',
            statements: [
              {
                revision: { kind: 'accepted_claim', revision_id: FIXTURE_ID },
                text,
                text_span: { start, end: start + [...text].length, complete },
                citation: {
                  revision_id: FIXTURE_ID,
                  source_ref: 'recorded-source',
                  observed_at: FIXTURE_DATE,
                },
              },
            ],
          }
        : revision.kind === 'document'
          ? {
              kind: 'governed_document',
              document_kind: revision.document_kind,
              slots: [
                {
                  key: 'purpose',
                  text,
                  text_span: { start, end: start + [...text].length, complete },
                  citations: [],
                },
              ],
              components: [],
            }
          : revision.kind === 'derived'
            ? { kind: 'derived_view', members: [] }
            : {
                kind: 'authored_article',
                markdown: text,
                markdown_span: { start, end: start + [...text].length, complete },
              };
  const collection = collectionState();
  const state: ReaderPage['read_state'] = {
    version: collection.version,
    scope_token: collection.scope_token,
    library_fingerprint: collection.library_fingerprint,
    observed_at: collection.observed_at,
    kind: 'page',
    page_key: pageKey,
    displayed_revision: revision,
    current_revision: revision,
    content_window_index: index,
    body_hash: `body-${index}`,
    link_basis_hash: `links-${index}`,
    temporal_basis: options.historical ? 'historical_body_current_visibility' : 'current_library',
  };
  return readerPageSchema.parse({
    status: 'readable',
    content_window: { index, complete, next_cursor: complete ? null : `content-${index + 1}` },
    entry: {
      page_key: pageKey,
      subject_slug: pageKey.split(':').at(-1),
      title: options.title ?? 'Company overview',
      authority_kind: content.kind,
      classification: {
        type: 'concept',
        basis: 'authored_metadata',
        reference: null,
        filing: { state: 'classified', folder: null, basis: 'domain_identity' },
      },
      eligibility: {
        library_readable: true,
        canonical_claim_context: content.kind === 'accepted_claims',
        authored_context:
          content.kind === 'native_brain' ? 'agent_approval_required' : 'not_applicable',
        authority_label:
          content.kind === 'native_brain' ? 'Accepted in Brain' : 'Recorded knowledge',
      },
      revision,
      updated_at: FIXTURE_DATE,
      as_of: FIXTURE_DATE,
      matched_fields: [],
      excerpt: null,
    },
    content,
    properties: [],
    links: {
      links: [],
      read_state: state,
      pagination: { limit: 50, next_cursor: null, complete: true },
      truncated: false,
      visible_count: 0,
      direction: 'outgoing',
      history_availability: 'available',
    },
    actions: [],
    alias_from: null,
    mode: options.historical ? 'historical' : 'current',
    displayed_revision: revision,
    current_revision: revision,
    previous_revision: null,
    history_scope:
      content.kind === 'native_brain'
        ? 'whole_native_page'
        : content.kind === 'accepted_claims'
          ? 'claim_projection'
          : 'article',
    read_state: state,
  });
}
/** A page type as the backend's catalog declares it: key, display label, group, behaviour. */
export type BrainPageType = {
  key: string;
  label: string;
  group: BrainGroup;
  behaviour: BrainBehaviour;
};
/**
 * One real page type per filing group, taken from `PAGE_CATALOG`
 * (`backend/organization_knowledge/business_pages.py`), in Mark's fixed group order. `icp`
 * is the case the screen shows: a typed page whose `BusinessType` is `unclassified`.
 */
export const BRAIN_PAGE_TYPES: readonly BrainPageType[] = [
  { key: 'product', label: 'Product', group: 'company', behaviour: 'evergreen' },
  { key: 'icp', label: 'ICP', group: 'market', behaviour: 'evergreen' },
  { key: 'positioning', label: 'Positioning', group: 'story', behaviour: 'evergreen' },
  { key: 'gtm-motion', label: 'GTM motion', group: 'motion', behaviour: 'learned' },
  { key: 'decision', label: 'Decision', group: 'memory', behaviour: 'log' },
  { key: 'open-question', label: 'Open question', group: 'support', behaviour: 'log' },
];
/**
 * A catalog entry for one page type. The classification keeps a normal `BusinessType`
 * (`unclassified` unless a case says otherwise) and adds the page type on top, exactly as
 * the wire does; the filing basis is `native_type`, the reason the page is filed by type.
 */
export function typedEntry(
  type: BrainPageType,
  options: {
    pageKey?: string;
    title?: string;
    businessType?: CatalogEntry['classification']['type'];
    filing?: CatalogEntry['classification']['filing'];
  } = {}
): CatalogEntry {
  const entry = readerFixture({
    pageKey: options.pageKey ?? `brain:${type.key}`,
    title: options.title ?? type.label,
  }).entry;
  return {
    ...entry,
    classification: {
      ...entry.classification,
      type: options.businessType ?? 'unclassified',
      filing: options.filing ?? { state: 'classified', folder: null, basis: 'native_type' },
      brain_type: {
        key: type.key,
        label: type.label,
        group: type.group,
        behaviour: type.behaviour,
      },
    },
  };
}
/** One typed entry per filing group, in Mark's order. */
export const BRAIN_TYPED_ENTRIES: readonly CatalogEntry[] = BRAIN_PAGE_TYPES.map(type =>
  typedEntry(type)
);
/** A reader page whose entry carries the page type. */
export function typedPage(
  type: BrainPageType,
  options: { pageKey?: string; title?: string; text?: string } = {}
): ReaderPage {
  const page = readerFixture({
    pageKey: options.pageKey ?? `brain:${type.key}`,
    title: options.title ?? type.label,
    text: options.text,
  });
  return { ...page, entry: typedEntry(type, options) as ReaderPage['entry'] };
}
export function catalogFixture(
  entries: CatalogEntry[] = [readerFixture().entry],
  complete = true,
  /** The classification facets the catalog measured; Browse needs a matching key. */
  classifications: Array<{ key: string; label: string }> = [
    { key: 'concept', label: 'Concepts' },
  ]
): CatalogPage {
  return catalogPageSchema.parse({
    schema_version: 'company_brain_catalog.v2',
    entries,
    counts: {
      library_pages: complete ? entries.length : null,
      counts_complete: complete,
      by_authority: [],
    },
    pagination: { limit: 50, next_cursor: complete ? null : 'next-catalog', complete },
    read_state: collectionState(),
    receipt: { receipt_id: FIXTURE_ID, request_id: 'fixture-request' },
    facets: {
      scope: 'filtered_library',
      basis_hash: 'facet-1',
      classifications: classifications.map(facet => ({
        key: facet.key,
        label: facet.label,
        count: complete ? entries.length : null,
        count_basis: complete ? 'exact' : 'not_measured',
      })),
      authorities: [],
      filing: [],
      complete,
      next_cursor: complete ? null : 'next-facet',
    },
  });
}
/**
 * One whole-library answer in the shape E1 serves: no hits unless a caller supplies them.
 * The coverage counts are the indexed populations the answer was read from.
 */
export function librarySearchFixture(
  query: string,
  overrides: Partial<LibrarySearch> = {}
): LibrarySearch {
  const question = query.trim() || 'library';
  return librarySearchSchema.parse({
    query: question,
    reading: { terms: [question], corrected: [], related: [] },
    results: [],
    total_matches: 0,
    searched: {
      native_pages: 12,
      entity_pages: 1300,
      entity_pages_unread: 0,
      complete: true,
      other_pages: 0,
      coverage: 'known',
    },
    elapsed_ms: 12,
    ...overrides,
  });
}
/** Synthetic, test-local library graph read state; the token is also the continuation. */
export function libraryReadState(token = 'graph-final'): LibraryGraphReadState {
  return {
    version: 'company_brain_read.v2',
    scope_token: token,
    library_fingerprint: 'library-graph-visible',
    observed_at: FIXTURE_DATE,
    kind: 'collection',
    purpose: 'library_graph',
    query_hash: 'query-library_graph',
  };
}
/**
 * One bounded aggregate preview payload. It is a different shape from a walk window on
 * purpose: labels and adjacency only, capped, with the population totals it could not
 * hold. Tests use it to prove the canvas paints without waiting for a walk.
 */
export function graphPreviewFixture(
  nodes: Array<{ id: string; kind?: string; label?: string; group?: BrainGroup }> = [],
  edges: Array<{ src: string; dst: string; kind?: string; weight?: number }> = [],
  options: {
    nodeTotal?: number | null;
    edgeTotal?: number | null;
    /** The opt-in `fold=bulk` response's folded populations. */
    groups?: GraphPreviewGroup[];
  } = {}
): GraphPreview {
  const nodeTotal = options.nodeTotal ?? null;
  const edgeTotal = options.edgeTotal ?? null;
  const groups = options.groups ?? [];
  const groupedCount = groups.reduce((sum, group) => sum + group.count, 0);
  return {
    scope: 'accepted',
    nodes: nodes.map(node => ({
      id: node.id,
      kind: node.kind ?? 'company',
      label: node.label ?? node.id,
      ...(node.group ? { group: node.group } : {}),
    })),
    edges: edges.map(edge => ({
      src: edge.src,
      dst: edge.dst,
      kind: edge.kind ?? 'mentions',
      ...(edge.weight !== undefined ? { weight: edge.weight } : {}),
    })),
    ...(groups.length ? { groups } : {}),
    caps: { nodes: 500, edges: 2000 },
    coverage: {
      node_count: nodes.length,
      edge_count: edges.length,
      node_total: nodeTotal,
      edge_total: edgeTotal,
      ...(groups.length ? { grouped_count: groupedCount } : {}),
      truncated: nodeTotal !== null || edgeTotal !== null,
    },
  };
}
/**
 * A small library with nothing to fold: 2 concepts and one source, no groups, not capped.
 * The no-groups path must keep every existing string and model unchanged.
 */
export function smallLibraryPreview(): GraphPreview {
  return graphPreviewFixture(
    [
      { id: 'article:concept-1', kind: 'concept', label: 'Concept 1' },
      { id: 'article:concept-2', kind: 'concept', label: 'Concept 2' },
      { id: 'source:document-1', kind: 'source_document', label: 'Source 1' },
    ],
    [
      { src: 'article:concept-1', dst: 'article:concept-2', kind: 'mentions' },
      { src: 'article:concept-1', dst: 'source:document-1', kind: 'mentions' },
    ]
  );
}
/**
 * The bounded aggregate preview (`catalog/graph/preview/`) for synthetic pages.
 *
 * Same subject keys as the walk, reduced to what the server actually sends: id, kind and
 * label, plus the resolved typed edges between selected nodes. Unresolved or one-ended
 * edges are dropped for the same reason the server drops them -- a preview never carries
 * a dangling edge. The default payload is uncapped (`coverage.truncated` false); passing
 * `graphPreviewFixture(..., { nodeTotal, edgeTotal })` as the fourth `readerHandlers`
 * argument serves the capped shape (`truncated` true), so both states are reachable
 * without inventing a query parameter the endpoint does not have.
 */
export function previewFromPages(pages: ReaderPage[], edges: LibraryEdge[] = []): GraphPreview {
  const entries = new Map<string, CatalogEntry>();
  // Several projections can be members of one page; the server keeps the first and
  // collapses the rest, so the preview never repeats a node id.
  for (const page of pages)
    if (page.entry.authority_kind !== 'derived_view' && !entries.has(page.entry.page_key))
      entries.set(page.entry.page_key, page.entry);
  const drawable = edges.flatMap(edge => {
    const dst = edge.target_page_key;
    if (edge.resolution !== 'resolved' || dst === null) return [];
    if (!entries.has(edge.source_page_key) || !entries.has(dst)) return [];
    return [{ src: edge.source_page_key, dst, kind: edge.relationship_type ?? 'mentions' }];
  });
  return graphPreviewFixture(
    [...entries.values()].map(entry => ({
      id: entry.page_key,
      kind: entry.classification.brain_type?.key ?? entry.classification.type,
      label: entry.title,
      ...(entry.classification.brain_type ? { group: entry.classification.brain_type.group } : {}),
    })),
    drawable
  );
}
/**
 * One `graph/` window over synthetic test pages. Nodes are catalog entries with
 * no search match or excerpt; edges default to none. `loaded` carries the running
 * totals when a test builds a later window of the same chain.
 */
export function libraryGraphFixture(
  nodes: CatalogEntry[],
  edges: LibraryEdge[] = [],
  options: { cursor?: string | null; loaded?: { nodes: number; edges: number } } = {}
): LibraryGraphPage {
  const cursor = options.cursor ?? null;
  return {
    schema_version: 'company_brain_catalog.v2',
    scope: 'library',
    nodes: nodes.map(node => ({ ...node, matched_fields: [], excerpt: null })),
    edges,
    coverage: {
      nodes_loaded: options.loaded?.nodes ?? nodes.length,
      edges_loaded: options.loaded?.edges ?? edges.length,
      complete: cursor === null,
    },
    pagination: { limit: 100, next_cursor: cursor, complete: cursor === null },
    read_state: libraryReadState(cursor ?? 'graph-final'),
    receipt: { receipt_id: FIXTURE_ID, request_id: 'fixture-graph' },
  };
}
export function readerHandlers(
  pages: ReaderPage[] = [readerFixture()],
  graphEdges: LibraryEdge[] = [],
  histories: Readonly<Record<string, readonly HistoryPage[]>> = {},
  preview: GraphPreview = previewFromPages(pages, graphEdges)
) {
  const requests: URL[] = [];
  const graphRequests: Request[] = [];
  const previewRequests: Request[] = [];
  const historyRequests: Request[] = [];
  const neighborRequests: URL[] = [];
  let window = 0;
  const handlers = [
    // The page-scoped neighbor read: one page's own connections. Registered ahead of the
    // library-wide routes so the more specific path matches, and answered from the same
    // synthetic pages and edges — a fixture page's neighbors are the edges incident to
    // it, which is what the server's page-scoped read returns.
    http.get('*/api/v1/organization-knowledge/wiki/catalog/graph/neighbors/', ({ request }) => {
      const url = new URL(request.url);
      const key = url.searchParams.get('page_key') ?? '';
      neighborRequests.push(url);
      const entries = new Map(
        pages
          .filter(page => page.entry.authority_kind !== 'derived_view')
          .map(page => [page.entry.page_key, page.entry] as const)
      );
      const root = entries.get(key);
      if (!root) return HttpResponse.json({ detail: 'Page unavailable.' }, { status: 404 });
      const neighbors = graphEdges.flatMap(edge => {
        const dst = edge.target_page_key;
        if (edge.resolution !== 'resolved' || dst === null) return [];
        if (edge.source_page_key !== key && dst !== key) return [];
        const other = entries.get(edge.source_page_key === key ? dst : edge.source_page_key);
        if (!other || other.page_key === key) return [];
        return [
          {
            id: other.page_key,
            kind: other.classification.type,
            label: other.title,
            relationship: edge.relationship_type ?? 'mentions',
            direction: edge.source_page_key === key ? 'outgoing' : 'incoming',
            via: null,
            via_label: null,
          },
        ];
      });
      return HttpResponse.json({
        scope: 'accepted',
        // Answer the depth the client asked for: a mock that replies to a different
        // question hides the client's own mistake.
        depth: url.searchParams.get('depth') === '2' ? 2 : 1,
        page: { id: root.page_key, kind: root.classification.type, label: root.title },
        neighbors,
        coverage: {
          rows: neighbors.length,
          relationships: neighbors.length,
          relationship_total: null,
          truncated: false,
        },
        caps: { neighbors: 100 },
      });
    }),
    // The bounded preview the canvas paints first. Registered ahead of the walk's own
    // `catalog/graph/` route so the more specific path matches, and answered from the
    // same synthetic pages: a preview-first visit has a first paint with no backend.
    http.get('*/api/v1/organization-knowledge/wiki/catalog/graph/preview/', ({ request }) => {
      previewRequests.push(request);
      return HttpResponse.json(preview);
    }),
    // The library graph is served from the same synthetic pages, one complete window.
    http.get('*/api/v1/organization-knowledge/wiki/catalog/graph/', ({ request }) => {
      graphRequests.push(request);
      return HttpResponse.json(
        libraryGraphFixture(
          pages.map(page => page.entry).filter(entry => entry.authority_kind !== 'derived_view'),
          graphEdges
        )
      );
    }),
    http.get('*/api/v1/organization-knowledge/wiki/catalog/', ({ request }) => {
      const url = new URL(request.url);
      requests.push(url);
      const q = (url.searchParams.get('q') ?? '').toLowerCase();
      const entries = pages
        .filter(
          page =>
            !q ||
            `${page.entry.title} ${'markdown' in page.content ? page.content.markdown : ''}`
              .toLowerCase()
              .includes(q)
        )
        .map(page => page.entry);
      return HttpResponse.json(catalogFixture(entries));
    }),
    http.get('*/api/v1/organization-knowledge/wiki/catalog/pages/', ({ request }) => {
      const url = new URL(request.url);
      requests.push(url);
      const key = url.searchParams.get('page_key') ?? url.searchParams.get('address');
      const page = pages.find(
        page => page.entry.page_key === key || page.entry.subject_slug === key
      );
      if (!page) return HttpResponse.json({ detail: 'Unavailable' }, { status: 404 });
      if (url.searchParams.get('op') === 'resolve')
        return HttpResponse.json({
          status: 'resolved',
          page_key: page.entry.page_key,
          alias_from: key,
          focus_claim: null,
          requested_revision: null,
          current_revision: page.current_revision,
          read_state: collectionState('resolve'),
        });
      if (url.searchParams.get('op') === 'history') {
        historyRequests.push(request);
        const claim = url.searchParams.get('claim_revision_id');
        if (page.history_scope === 'claim_projection') {
          if (!claim)
            return HttpResponse.json({ detail: 'Invalid catalog request.' }, { status: 400 });
          if (
            page.content.kind !== 'accepted_claims' ||
            !page.content.statements.some(row => row.revision.revision_id === claim)
          )
            return HttpResponse.json({ detail: 'Unavailable' }, { status: 404 });
        }
        const chain = claim ? histories[claim] : undefined;
        const cursor = url.searchParams.get('cursor');
        const index = cursor
          ? (chain?.findIndex((_, i) => i > 0 && chain[i - 1].pagination.next_cursor === cursor) ??
            -1)
          : 0;
        if (
          index < 0 ||
          (cursor &&
            request.headers.get('X-Knowledge-Read-State') !==
              chain?.[index - 1].read_state.scope_token)
        )
          return HttpResponse.json({ detail: 'Read changed' }, { status: 409 });
        return HttpResponse.json(
          chain?.[index] ?? {
            scope: page.history_scope,
            entries: [],
            pagination: { limit: 50, next_cursor: null, complete: true },
            read_state: collectionState('history'),
          }
        );
      }
      window += 1;
      return HttpResponse.json(page);
    }),
  ];
  return {
    handlers,
    requests,
    graphRequests,
    previewRequests,
    historyRequests,
    neighborRequests,
    get reads() {
      return window;
    },
  };
}
export function pendingFixture(cursor: string): Extract<ReaderResult, { status: 'incomplete' }> {
  return {
    schema_version: 'company_brain_catalog.v2',
    status: 'incomplete',
    phase: 'verification',
    next_cursor: cursor,
    scope_token: `private-${cursor}`,
  };
}

export function readerHarness(initialEntry = '/knowledge') {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false },
      mutations: { retry: false },
    },
  });
  // One session entry, the same key the product's hooks read. Binah's session
  // payload is the authority for both the identity and the entitlements
  // projections, so seeding it is what a signed-in page already has.
  client.setQueryData(['session'], {
    authenticated: true,
    user_id: '9',
    username: 'reader-user',
    role: 'admin',
    organization: { id: FIXTURE_ID, name: 'Fixture' },
  });
  const wrapper = ({ children }: PropsWithChildren) =>
    createElement(
      QueryClientProvider,
      { client },
      createElement(MemoryRouter, { initialEntries: [initialEntry] }, children)
    );
  return { client, wrapper };
}

export function batchLinksFixture(
  sources: PageReadState[],
  links: Link[] = [],
  direction: LinkPage['direction'] = 'outgoing',
  cursor: string | null = null
): LinkPage {
  return linkPageSchema.parse({
    links,
    direction,
    read_state: {
      version: 'company_brain_read.v2',
      kind: 'batch_links',
      scope_token: `batch-${cursor ?? 'complete'}`,
      library_fingerprint: `batch-digest-${sources.map(source => `${source.library_fingerprint}:${source.content_window_index}`).join('|')}`,
      observed_at: FIXTURE_DATE,
      query_hash: `batch-${direction}`,
      sources: sources.map(source =>
        pageReadBindingSchema.parse({
          page_key: source.page_key,
          displayed_revision: source.displayed_revision,
          current_revision: source.current_revision,
          content_window_index: source.content_window_index,
          body_hash: source.body_hash,
          link_basis_hash: source.link_basis_hash,
          temporal_basis: source.temporal_basis,
        })
      ),
    },
    pagination: { limit: 100, complete: cursor === null, next_cursor: cursor },
    truncated: cursor !== null,
    visible_count: links.length,
    history_availability: 'available',
  });
}

/** Synthetic projection history, independently bound per selected claim. */
export function projectionHistoryFixture(
  claimRevisionId: string,
  reason: string,
  cursor: string | null = null
): HistoryPage {
  return historyPageSchema.parse({
    scope: 'claim_projection',
    entries: [
      {
        revision: { kind: 'accepted_claim', revision_id: claimRevisionId },
        previous_revision: null,
        created_at: FIXTURE_DATE,
        actor: null,
        reason_preview: { text: reason, complete: true },
        is_current: cursor !== null,
      },
    ],
    pagination: { limit: 50, next_cursor: cursor, complete: cursor === null },
    read_state: {
      ...collectionState('history'),
      query_hash: `projection-${claimRevisionId}`,
      scope_token: `history-${claimRevisionId}-${cursor ?? 'end'}`,
    },
  });
}
