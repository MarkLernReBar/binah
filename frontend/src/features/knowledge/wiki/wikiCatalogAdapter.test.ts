import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiClientError, requestJson } from '@/data/apiClient';
import {
  CatalogProtocolError,
  fetchWikiCatalog,
  fetchWikiCatalogChanges,
  fetchWikiCatalogHistory,
  fetchWikiCatalogLinks,
  fetchWikiCatalogPage,
  fetchWikiGraphPreview,
  parseCatalogResponse,
  resolveWikiCatalogPage,
} from './wikiCatalogAdapter';
import {
  batchLinkReadStateSchema,
  batchLinkRequestSchema,
  recordedReasonPreviewSchema,
  recordedReasonFragmentSchema,
  recentChangeSchema,
  catalogEntrySchema,
  catalogPageSchema,
  catalogPaginationSchema,
  contentSchema,
  historyPageSchema,
  linkPageSchema,
  ownerActionSchema,
  readerPageSchema,
  readerResultSchema,
  contentWindowSchema,
  textSpanSchema,
  recentChangePageSchema,
  resolutionSchema,
  revisionRefSchema,
  type CatalogEntry,
  type CatalogPage,
  type CollectionReadState,
  type LinkPage,
  type PageReadState,
  type ReaderPage,
  type RevisionRef,
} from './wikiCatalogContracts';

vi.mock('@/data/apiClient', async importOriginal => {
  const actual = await importOriginal<typeof import('@/data/apiClient')>();
  return { ...actual, requestJson: vi.fn() };
});
const request = vi.mocked(requestJson);
const ID = '11111111-1111-4111-8111-111111111111';
const ID2 = '22222222-2222-4222-8222-222222222222';
const DATE = '2026-10-11T12:00:00Z';
const revision: RevisionRef = { kind: 'article', subject_key: 'article:a', revision_number: 1 };
const common = {
  version: 'company_brain_read.v2' as const,
  scope_token: 'private-scope',
  library_fingerprint: 'fingerprint',
  observed_at: DATE,
};
const collection: CollectionReadState = {
  ...common,
  kind: 'collection',
  purpose: 'catalog',
  query_hash: 'query',
};
const pageState: PageReadState = {
  ...common,
  kind: 'page',
  page_key: 'article:a',
  displayed_revision: revision,
  current_revision: revision,
  content_window_index: 0,
  body_hash: 'body',
  link_basis_hash: 'links',
  temporal_basis: 'current_library',
};
const entry: CatalogEntry = {
  page_key: 'article:a',
  subject_slug: 'a',
  title: 'Article A',
  authority_kind: 'authored_article',
  classification: {
    type: 'unclassified',
    basis: 'not_recorded',
    reference: null,
    filing: { state: 'needs_home', folder: null, basis: 'not_recorded' },
  },
  eligibility: {
    library_readable: true,
    canonical_claim_context: false,
    authored_context: 'eligible',
    authority_label: 'Authored article',
  },
  revision,
  updated_at: DATE,
  as_of: DATE,
  matched_fields: [],
  excerpt: null,
};
const pagination = { limit: 50, next_cursor: null, complete: true };
const scan = {
  scanned_events: 0,
  authorized_events: 0,
  ledger_exhausted: true,
  stop: 'ledger_exhausted',
};
const receipt = { receipt_id: ID, request_id: 'request' };
const links: LinkPage = {
  links: [],
  read_state: pageState,
  pagination,
  truncated: false,
  visible_count: 0,
  direction: 'outgoing',
  history_availability: 'available',
};
const reader: ReaderPage = {
  status: 'readable',
  content_window: { index: 0, complete: true, next_cursor: null },
  entry,
  content: {
    kind: 'authored_article',
    markdown: 'Article text',
    markdown_span: { start: 0, end: 12, complete: true },
  },
  properties: [],
  links,
  actions: [],
  alias_from: null,
  mode: 'current',
  displayed_revision: revision,
  current_revision: revision,
  previous_revision: null,
  history_scope: 'article',
  read_state: pageState,
};
const catalog: CatalogPage = {
  schema_version: 'company_brain_catalog.v2',
  entries: [entry],
  counts: {
    library_pages: 1,
    counts_complete: true,
    by_authority: [{ key: 'authored_article', label: 'Notes', count: 1, count_basis: 'exact' }],
  },
  pagination,
  read_state: collection,
  receipt,
  facets: {
    scope: 'filtered_library',
    basis_hash: 'query',
    classifications: [],
    authorities: [],
    filing: [],
    complete: true,
    next_cursor: null,
  },
};

beforeEach(() => request.mockReset());

describe('closed Company Brain contracts', () => {
  it('parses every immutable revision branch without intake IDs', () => {
    const refs: RevisionRef[] = [
      revision,
      {
        kind: 'accepted_set',
        page_key: 'entity:company:a',
        current_revision_ids: [ID],
        revision_set_hash: 'hash',
        truncated: false,
      },
      { kind: 'accepted_claim', revision_id: ID },
      { kind: 'native', page_id: ID, revision_id: ID2, version: 2 },
      {
        kind: 'native_unversioned',
        page_id: ID,
        content_hash: 'hash',
        reason: 'immutable_revision_not_recorded',
      },
      { kind: 'document', subject_key: 'playbook:launch', document_kind: 'playbook', revision: 1 },
      {
        kind: 'document',
        subject_key: `motion_brief:${ID}`,
        document_kind: 'motion_brief',
        revision: 2,
      },
      { kind: 'derived', scope_token: 'opaque', as_of: DATE },
    ];
    for (const ref of refs) expect(revisionRefSchema.parse(ref)).toEqual(ref);
    expect(() => revisionRefSchema.parse({ ...revision, revision_id: ID })).toThrow();
    expect(() => revisionRefSchema.parse({ kind: 'invented', revision: 1 })).toThrow();
    expect(() => revisionRefSchema.parse({ ...revision, revision_number: 1.5 })).toThrow();
  });

  it('parses all content authorities and rejects synthetic citation shapes', () => {
    const values = [
      {
        kind: 'accepted_claims',
        statements: [
          {
            revision: { kind: 'accepted_claim', revision_id: ID },
            text: 'Fact',
            text_span: { start: 0, end: 4, complete: true },
            citation: { revision_id: ID, source_ref: 'source:real', observed_at: DATE },
          },
        ],
      },
      {
        kind: 'authored_article',
        markdown: 'Note',
        markdown_span: { start: 0, end: 4, complete: true },
      },
      {
        kind: 'native_brain',
        revision_reason: null,
        markdown: 'Native text',
        markdown_span: { start: 0, end: 11, complete: true },
        claims: [
          {
            id: ID,
            text: 'Accepted native claim',
            text_span: { start: 0, end: 21, complete: true },
            source_ref: 'human:record',
            observed_at: DATE,
          },
        ],
      },
      {
        kind: 'governed_document',
        document_kind: 'playbook',
        slots: [{ key: 'date', text: null, text_span: null, citations: [] }],
        components: [],
      },
      { kind: 'derived_view', members: [] },
    ];
    for (const value of values) expect(contentSchema.parse(value)).toEqual(value);
    expect(() =>
      contentSchema.parse({ kind: 'authored_article', markdown: 'Note', citation: ID })
    ).toThrow();
  });

  it('keeps verification content-free and validates Unicode content windows', () => {
    const pending = {
      schema_version: 'company_brain_catalog.v2',
      status: 'incomplete',
      phase: 'verification',
      next_cursor: 'next',
      scope_token: 'scope',
    };
    expect(readerResultSchema.parse(pending)).toEqual(pending);
    for (const field of ['entry', 'actions', 'displayed_revision', 'content', 'body_hash'])
      expect(() => readerResultSchema.parse({ ...pending, [field]: 'secret' })).toThrow();
    for (const phase of ['delivery', 'complete', 'unknown'])
      expect(() => readerResultSchema.parse({ ...pending, phase })).toThrow();
    const fragment = '🙂e\u0301[[tar';
    const content = {
      kind: 'authored_article',
      markdown: fragment,
      markdown_span: { start: 7, end: 7 + [...fragment].length, complete: false },
    };
    expect(contentSchema.parse(content)).toEqual(content);
    expect(() =>
      contentSchema.parse({
        ...content,
        markdown_span: { ...content.markdown_span, end: 7 + fragment.length },
      })
    ).toThrow();
    for (const invalid of [-1, 0.5, Infinity, NaN, '0'])
      expect(() => textSpanSchema.parse({ start: invalid, end: 1, complete: true })).toThrow();
    expect(() =>
      contentWindowSchema.parse({ index: 0, complete: true, next_cursor: 'extra' })
    ).toThrow();
    expect(() =>
      contentWindowSchema.parse({ index: 0, complete: false, next_cursor: null })
    ).toThrow();
    const nextState = { ...pageState, content_window_index: 1, body_hash: 'next' };
    const next = {
      ...reader,
      content,
      content_window: { index: 1, complete: false, next_cursor: 'next' },
      read_state: nextState,
      links: { ...links, read_state: nextState },
    };
    expect(readerResultSchema.parse(next)).toEqual(next);
    expect(() =>
      readerResultSchema.parse({ ...next, content_window: { ...next.content_window, index: 0 } })
    ).toThrow();
    expect(() => readerResultSchema.parse({ ...next, links })).toThrow();
  });

  it('parses explicit document fragments and native claim-only windows without invented text', () => {
    const component = {
      field: 'resolved_binding',
      key: 'launch_date',
      representation: 'json',
      availability: 'available',
      text: '["a',
      text_span: { start: 0, end: 3, complete: false },
      citations: [],
    };
    const document = {
      kind: 'governed_document',
      document_kind: 'motion_brief',
      slots: [],
      components: [component],
    };
    expect(contentSchema.parse(document)).toEqual(document);
    expect(() =>
      contentSchema.parse({
        ...document,
        components: [{ ...component, availability: 'unavailable' }],
      })
    ).toThrow();
    expect(() =>
      contentSchema.parse({
        ...document,
        components: [{ ...component, field: 'arbitrary_payload' }],
      })
    ).toThrow();
    const native = {
      kind: 'native_brain',
      revision_reason: null,
      markdown: '',
      markdown_span: { start: 12345, end: 12345, complete: true },
      claims: [
        {
          id: ID,
          text: 'x',
          text_span: { start: 123, end: 124, complete: false },
          source_ref: 'human:record',
          observed_at: DATE,
        },
      ],
    };
    expect(contentSchema.parse(native)).toEqual(native);
    expect(() =>
      contentSchema.parse({ ...native, markdown_span: { start: 0, end: 1, complete: true } })
    ).toThrow();
    expect(
      revisionRefSchema.parse({
        kind: 'native_unversioned',
        page_id: ID,
        content_hash: 'full',
        reason: 'current_content_not_revision_bound',
      }).kind
    ).toBe('native_unversioned');
  });

  it('validates joint authority, revision, temporal and link bindings', () => {
    expect(readerPageSchema.parse(reader)).toEqual(reader);
    expect(() =>
      readerPageSchema.parse({
        ...reader,
        content: { kind: 'native_brain', revision_reason: null, markdown: 'Wrong', claims: [] },
      })
    ).toThrow();
    expect(() =>
      readerPageSchema.parse({ ...reader, displayed_revision: { ...revision, revision_number: 2 } })
    ).toThrow();
    expect(() => readerPageSchema.parse({ ...reader, mode: 'historical' })).toThrow();
    expect(() =>
      catalogEntrySchema.parse({ ...entry, authority_kind: 'accepted_claims' })
    ).toThrow();
    expect(() => catalogEntrySchema.parse({ ...entry, page_key: 'article:b' })).toThrow();
    expect(() =>
      readerPageSchema.parse({
        ...reader,
        links: { ...links, read_state: { ...pageState, body_hash: 'different' } },
      })
    ).toThrow();
  });

  it('keeps partial list, partial facets and incomplete resolution explicit', () => {
    const partial = {
      ...catalog,
      entries: [],
      pagination: { ...pagination, complete: false, next_cursor: 'continue' },
      counts: { library_pages: null, counts_complete: false, by_authority: [] },
      facets: {
        ...catalog.facets,
        complete: false,
        next_cursor: 'facets-continue',
        authorities: [
          { key: 'authored_article', label: 'Notes', count: 2, count_basis: 'lower_bound' },
        ],
      },
    };
    expect(catalogPageSchema.parse(partial).counts.library_pages).toBeNull();
    expect(
      catalogPageSchema.parse({ ...catalog, pagination: partial.pagination }).facets.complete
    ).toBe(true);
    expect(
      resolutionSchema.parse({
        schema_version: 'company_brain_catalog.v2',
        status: 'incomplete',
        next_cursor: 'continue',
        scope_token: 'scope',
      })
    ).toEqual({
      schema_version: 'company_brain_catalog.v2',
      status: 'incomplete',
      next_cursor: 'continue',
      scope_token: 'scope',
    });
    for (const value of [
      { ...pagination, complete: false },
      { ...pagination, next_cursor: '' },
      { ...pagination, limit: 0 },
      { ...pagination, limit: 101 },
      { ...pagination, limit: Infinity },
    ])
      expect(() => catalogPaginationSchema.parse(value)).toThrow();
    expect(() =>
      catalogPageSchema.parse({
        ...partial,
        counts: { library_pages: 0, counts_complete: false, by_authority: [] },
      })
    ).toThrow();
    expect(() =>
      resolutionSchema.parse({
        schema_version: 'company_brain_catalog.v2',
        status: 'incomplete',
        next_cursor: 'c',
        scope_token: 's',
        title: 'Private',
      })
    ).toThrow();
  });

  it('accepts the answer bound a catalog page reports and refuses an unknown bound field', () => {
    const bound = {
      bound_seconds: 13,
      elapsed_seconds: 0.42,
      overhead_seconds: 0.31,
      closing_check: 'skipped_over_bound',
      entries_stop: 'deadline_expired',
    } as const;
    expect(catalogPageSchema.parse({ ...catalog, answer_bound: bound }).answer_bound).toEqual(
      bound
    );
    expect(catalogPageSchema.parse(catalog).answer_bound).toBeUndefined();
    expect(() =>
      catalogPageSchema.parse({ ...catalog, answer_bound: { ...bound, closing_check: 'maybe' } })
    ).toThrow();
    expect(() =>
      catalogPageSchema.parse({ ...catalog, answer_bound: { ...bound, private: 'x' } })
    ).toThrow();
  });

  it('requires each batch source binding rather than one representative page', () => {
    const {
      kind: _kind,
      version: _version,
      scope_token: _token,
      library_fingerprint: _fp,
      observed_at: _at,
      ...binding
    } = pageState;
    const batchState = {
      ...common,
      kind: 'batch_links' as const,
      query_hash: 'batch',
      sources: [binding],
    };
    expect(batchLinkReadStateSchema.parse(batchState)).toEqual(batchState);
    expect(() =>
      batchLinkReadStateSchema.parse({ ...batchState, sources: [binding, binding] })
    ).toThrow();
    expect(() => batchLinkReadStateSchema.parse({ ...batchState, sources: [] })).toThrow();
    const linked = {
      ...links,
      visible_count: 1,
      read_state: batchState,
      links: [
        {
          origin: 'article_mention',
          source_page_key: 'article:b',
          source_revision: { ...revision, subject_key: 'article:b' },
          source_content_window_index: 0,
          target_page_key: null,
          target_revision: null,
          relationship_type: null,
          resolution: 'unresolved_or_unavailable',
          anchor_text: 'Target',
          context_excerpt: null,
          evidence_revision_id: null,
        },
      ],
    };
    expect(() => linkPageSchema.parse(linked)).toThrow();
    const edge = {
      ...linked.links[0],
      source_page_key: pageState.page_key,
      source_revision: revision,
    };
    expect(linkPageSchema.safeParse({ ...linked, links: [edge] }).success).toBe(true);
    expect(
      linkPageSchema.safeParse({ ...linked, links: [{ ...edge, source_content_window_index: 1 }] })
        .success
    ).toBe(false);
    expect(
      linkPageSchema.parse({
        ...links,
        direction: 'incoming',
        history_availability: 'historical_graph_not_recorded',
      }).links
    ).toEqual([]);
  });

  it('refuses unsafe owner actions and respects the no-CAS native limitation', () => {
    const edit = {
      action: 'article_edit',
      owner: 'wiki_articles',
      target: revision,
      base: revision,
      owner_receipt: 'real-owner-receipt',
      availability: 'available',
      reason: null,
      concurrency: 'server_expected_revision',
    };
    expect(ownerActionSchema.parse(edit)).toEqual(edit);
    expect(() => ownerActionSchema.parse({ ...edit, owner_receipt: null })).toThrow();
    expect(() => ownerActionSchema.parse({ ...edit, url: '/execute' })).toThrow();
    const nativeRef = { kind: 'native', page_id: ID, revision_id: ID2, version: 1 };
    const native = {
      ...edit,
      action: 'native_restore',
      owner: 'brain',
      target: nativeRef,
      base: nativeRef,
      owner_receipt: null,
      concurrency: 'owner_latest_at_execution',
    };
    expect(ownerActionSchema.parse(native)).toEqual(native);
    expect(() =>
      ownerActionSchema.parse({ ...native, concurrency: 'server_expected_revision' })
    ).toThrow();
  });

  it('pins collection purpose for changes, history and resolution', () => {
    expect(
      recentChangePageSchema.parse({
        schema_version: catalog.schema_version,
        entries: [],
        pagination,
        scan,
        receipt,
        read_state: { ...collection, purpose: 'changes' },
      }).entries
    ).toEqual([]);
    expect(
      historyPageSchema.parse({
        scope: 'article',
        entries: [],
        pagination,
        read_state: { ...collection, purpose: 'history' },
      }).entries
    ).toEqual([]);
    expect(() =>
      historyPageSchema.parse({ scope: 'article', entries: [], pagination, read_state: collection })
    ).toThrow();
    expect(() =>
      recentChangePageSchema.parse({
        schema_version: catalog.schema_version,
        entries: [],
        pagination,
        scan,
        receipt,
        read_state: pageState,
      })
    ).toThrow();
  });

  it('requires a changes scan and ties its stop to completeness', () => {
    const page = {
      schema_version: catalog.schema_version,
      entries: [],
      pagination,
      scan,
      receipt,
      read_state: { ...collection, purpose: 'changes' },
    };
    expect(recentChangePageSchema.safeParse(page).success).toBe(true);
    expect(
      recentChangePageSchema.safeParse({
        schema_version: catalog.schema_version,
        entries: [],
        pagination,
        receipt,
        read_state: { ...collection, purpose: 'changes' },
      }).success
    ).toBe(false);
    expect(
      recentChangePageSchema.safeParse({
        ...page,
        pagination: { limit: 50, next_cursor: 'more', complete: false },
      }).success
    ).toBe(false);
    expect(
      recentChangePageSchema.safeParse({
        ...page,
        scan: { ...scan, stop: 'continuation' },
      }).success
    ).toBe(false);
  });
});

describe('stateless catalog adapter', () => {
  /**
   * The bounded preview always asks for the opt-in fold. A backend whose query validator
   * rejects unknown keys answers 400 for that one parameter rather than today's payload, so
   * the adapter retries once without it: a frontend released before the backend must keep
   * the first paint it has today instead of losing it to a 400.
   */
  it('always asks for the opt-in fold and retries once without it on a refusal', async () => {
    const preview = {
      scope: 'accepted' as const,
      nodes: [],
      edges: [],
      caps: { nodes: 500, edges: 2000 },
      coverage: {
        node_count: 0,
        edge_count: 0,
        node_total: null,
        edge_total: null,
        truncated: false,
      },
    };
    request.mockResolvedValueOnce(preview);
    await expect(fetchWikiGraphPreview()).resolves.toMatchObject({ scope: 'accepted' });
    expect(request.mock.calls[0][0]).toContain('fold=bulk');

    request.mockReset();
    request.mockRejectedValueOnce(new ApiClientError('rejected', 400, null));
    request.mockResolvedValueOnce(preview);
    await expect(fetchWikiGraphPreview()).resolves.toMatchObject({ scope: 'accepted' });
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[0][0]).toContain('fold=bulk');
    expect(request.mock.calls[1][0]).not.toContain('fold');
  });

  it('does not retry a cancel as a refusal of the fold parameter', async () => {
    const controller = new AbortController();
    controller.abort();
    request.mockRejectedValueOnce(new ApiClientError('cancelled', 400, null));
    await expect(fetchWikiGraphPreview({ signal: controller.signal })).rejects.toBeInstanceOf(
      ApiClientError
    );
    expect(request).toHaveBeenCalledTimes(1);
  });

  it('encodes selectors once and sends the scope token only in the header', async () => {
    request.mockResolvedValue(reader);
    const controller = new AbortController();
    await fetchWikiCatalogPage('article:a / ? &', {
      revision,
      expectedState: pageState,
      signal: controller.signal,
    });
    expect(request).toHaveBeenCalledTimes(1);
    const [path, options] = request.mock.calls[0];
    const url = new URL(path, 'https://local.invalid');
    expect(url.searchParams.get('page_key')).toBe('article:a / ? &');
    expect(JSON.parse(url.searchParams.get('revision') ?? '')).toEqual(revision);
    expect(path).not.toContain('private-scope');
    expect(options?.headers).toEqual({
      'X-Knowledge-Identity-Format': 'reference.v1',
      'X-Knowledge-Read-State': 'private-scope',
    });
    expect(options?.signal).toBe(controller.signal);
    expect(options?.method).toBe('GET');
  });

  it('returns pending verification and one content continuation without draining or storing state', async () => {
    const pending = {
      schema_version: 'company_brain_catalog.v2',
      status: 'incomplete',
      phase: 'verification',
      next_cursor: 'cursor & ?',
      scope_token: 'opaque-scope',
    };
    request.mockResolvedValueOnce(pending);
    expect(await fetchWikiCatalogPage('article:a')).toEqual(pending);
    request.mockResolvedValueOnce(reader);
    await fetchWikiCatalogPage('article:a', {
      cursor: pending.next_cursor,
      expectedState: pending,
    });
    expect(request).toHaveBeenCalledTimes(2);
    const [path, options] = request.mock.calls[1];
    expect(new URL(path, 'https://local.invalid').searchParams.get('cursor')).toBe('cursor & ?');
    expect(path).not.toContain('opaque-scope');
    expect(options?.headers).toEqual({
      'X-Knowledge-Identity-Format': 'reference.v1',
      'X-Knowledge-Read-State': 'opaque-scope',
    });
  });

  it('performs exactly one request per call with no cache or automatic drain', async () => {
    request.mockResolvedValue({
      ...catalog,
      pagination: { ...pagination, complete: false, next_cursor: 'cursor&?' },
    });
    await fetchWikiCatalog({ q: 'a & b' });
    await fetchWikiCatalog({ q: 'a & b' });
    expect(request).toHaveBeenCalledTimes(2);
    await fetchWikiCatalog({ q: 'a & b' }, { cursor: 'cursor&?' });
    const url = new URL(request.mock.calls[2][0], 'https://local.invalid');
    expect(url.searchParams.get('q')).toBe('a & b');
    expect(url.searchParams.get('cursor')).toBe('cursor&?');
  });

  it('makes one explicit batch POST and propagates every original failure object', async () => {
    request.mockResolvedValue({
      ...links,
      read_state: {
        ...common,
        kind: 'batch_links',
        query_hash: 'batch',
        sources: [
          {
            page_key: pageState.page_key,
            displayed_revision: revision,
            current_revision: revision,
            content_window_index: 0,
            body_hash: 'body',
            link_basis_hash: 'links',
            temporal_basis: 'current_library',
          },
        ],
      },
    });
    const signal = new AbortController().signal;
    await fetchWikiCatalogLinks(['article:a'], { sourceStates: [pageState], signal });
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0][0]).not.toContain(pageState.scope_token);
    expect(request.mock.calls[0][0]).not.toContain('?');
    expect(request.mock.calls[0][1]).toMatchObject({ method: 'POST', signal });
    expect(JSON.parse(String(request.mock.calls[0][1]?.body))).toEqual({
      sources: [pageState],
      direction: 'outgoing',
      depth: 1,
      limit: 100,
      cursor: null,
    });
    const failures = [400, 401, 403, 404, 409, 429, 500].map(
      status => new ApiClientError('Original', status, { status }, 'trace')
    );
    failures.push(new ApiClientError('Network', 0, null));
    for (const failure of failures) {
      request.mockRejectedValueOnce(failure);
      await expect(fetchWikiCatalog()).rejects.toBe(failure);
    }
    const aborted = new DOMException('Stopped', 'AbortError');
    request.mockRejectedValueOnce(aborted);
    await expect(fetchWikiCatalog()).rejects.toBe(aborted);
    const network = new TypeError('Network failed');
    request.mockRejectedValueOnce(network);
    await expect(fetchWikiCatalog()).rejects.toBe(network);
  });

  it('rejects malformed success without putting private data in the error', async () => {
    request.mockResolvedValue({
      ...catalog,
      entries: [{ ...entry, title: { secret: 'PRIVATE SENTINEL' } }],
    });
    await expect(fetchWikiCatalog()).rejects.toBeInstanceOf(CatalogProtocolError);
    try {
      parseCatalogResponse(catalogPageSchema, { private: 'PRIVATE SENTINEL' });
    } catch (error) {
      expect(String(error)).not.toContain('PRIVATE SENTINEL');
    }
  });

  it('uses exact operation names and selector fields', async () => {
    request.mockResolvedValue({
      schema_version: 'company_brain_catalog.v2',
      status: 'incomplete',
      next_cursor: 'next',
      scope_token: 'scope',
    });
    await resolveWikiCatalogPage('a & b', 'brain_slug', { cursor: 'cursor?' });
    expect(
      new URL(request.mock.calls[0][0], 'https://local.invalid').searchParams.get('address')
    ).toBe('a & b');
    request.mockResolvedValue({
      scope: 'article',
      entries: [],
      pagination,
      read_state: { ...collection, purpose: 'history' },
    });
    await fetchWikiCatalogHistory('article:a', { claimRevisionId: ID, limit: 20 });
    expect(
      new URL(request.mock.calls[1][0], 'https://local.invalid').searchParams.get(
        'claim_revision_id'
      )
    ).toBe(ID);
    request.mockResolvedValue({
      schema_version: catalog.schema_version,
      entries: [],
      pagination,
      scan,
      receipt,
      read_state: { ...collection, purpose: 'changes' },
    });
    await fetchWikiCatalogChanges({ limit: 30 });
    expect(request.mock.calls[2][0]).toContain('changes/?limit=30');
  });
});

describe('canonical owner target', () => {
  it('requires one exact displayed claim, never a grouped accepted set', () => {
    const exact = { kind: 'accepted_claim', revision_id: ID };
    const grouped = {
      kind: 'accepted_set',
      page_key: 'entity:company:acme',
      current_revision_ids: [ID],
      revision_set_hash: 'whole-membership',
      truncated: false,
    };
    const action = {
      action: 'canonical_correction',
      owner: 'accepted_knowledge',
      target: exact,
      base: grouped,
      owner_receipt: null,
      availability: 'available',
      reason: null,
      concurrency: 'owner_request_only',
    };
    expect(ownerActionSchema.safeParse(action).success).toBe(true);
    expect(ownerActionSchema.safeParse({ ...action, target: grouped }).success).toBe(false);
  });
});

it('distinguishes a completed bounded graph scan from a complete uncapped graph', () => {
  expect(linkPageSchema.safeParse({ ...links, direction: 'graph', truncated: true }).success).toBe(
    true
  );
  expect(
    linkPageSchema.safeParse({
      ...links,
      pagination: { limit: 50, complete: false, next_cursor: 'next' },
      truncated: false,
    }).success
  ).toBe(false);
});

it('closes batch source windows and numeric bounds without coercion', () => {
  const body = { sources: [pageState], direction: 'outgoing', depth: 1, limit: 100, cursor: null };
  expect(batchLinkRequestSchema.safeParse(body).success).toBe(true);
  expect(
    batchLinkRequestSchema.safeParse({ ...body, sources: [pageState, pageState] }).success
  ).toBe(false);
  expect(
    batchLinkRequestSchema.safeParse({
      ...body,
      sources: [pageState, { ...pageState, content_window_index: 1 }],
    }).success
  ).toBe(true);
  for (const invalid of [
    { ...body, extra: true },
    { ...body, sources: [] },
    {
      ...body,
      sources: Array.from({ length: 51 }, (_, content_window_index) => ({
        ...pageState,
        content_window_index,
      })),
    },
    { ...body, depth: '1' },
    { ...body, depth: true },
    { ...body, limit: 101 },
    { ...body, cursor: undefined },
    { ...body, sources: [{ ...pageState, body_hash: undefined }] },
  ])
    expect(batchLinkRequestSchema.safeParse(invalid).success).toBe(false);
});

it('preserves Unicode reason previews and exact fragment spans', () => {
  const preview = { text: '🙂'.repeat(2000), complete: false };
  expect(recordedReasonPreviewSchema.safeParse(preview).success).toBe(true);
  expect(
    recordedReasonPreviewSchema.safeParse({ ...preview, text: preview.text + 'x' }).success
  ).toBe(false);
  expect(recordedReasonPreviewSchema.safeParse({ text: '', complete: true }).success).toBe(false);
  const fragment = { text: '🙂e\u0301', text_span: { start: 2000, end: 2003, complete: false } };
  expect(recordedReasonFragmentSchema.safeParse(fragment).success).toBe(true);
  expect(
    recordedReasonFragmentSchema.safeParse({
      ...fragment,
      text_span: { ...fragment.text_span, end: 2004 },
    }).success
  ).toBe(false);
  const native = {
    kind: 'native_brain',
    markdown: '',
    markdown_span: { start: 0, end: 0, complete: true },
    claims: [],
    revision_reason: fragment,
  };
  expect(contentSchema.safeParse(native).success).toBe(true);
  expect(contentSchema.safeParse({ ...native, revision_reason: undefined }).success).toBe(false);
  const event = {
    page_key: `brain:${ID}`,
    page_title: 'Recorded native title',
    authority_kind: 'native_brain',
    revision: { kind: 'native', page_id: ID, revision_id: ID2, version: 1 },
    previous_revision: null,
    change: 'native_revision_recorded',
    changed_at: DATE,
    actor: null,
    reason_preview: preview,
  };
  expect(recentChangeSchema.safeParse(event).success).toBe(true);
  expect(recentChangeSchema.safeParse({ ...event, page_title: null }).success).toBe(true);
  expect(recentChangeSchema.safeParse({ ...event, page_title: '🙂'.repeat(255) }).success).toBe(
    true
  );
  for (const page_title of [undefined, '', 7, 'x'.repeat(256)]) {
    expect(recentChangeSchema.safeParse({ ...event, page_title }).success).toBe(false);
  }
  expect(recentChangeSchema.safeParse({ ...event, change: 'native_restored' }).success).toBe(false);
  expect(recentChangeSchema.safeParse({ ...event, reason: 'unbounded' }).success).toBe(false);
});

it('keeps legacy parsing explicit but refuses legacy or mixed negotiated responses', async () => {
  const legacy = {
    ...catalog,
    schema_version: 'company_brain_catalog.v1',
    read_state: { ...catalog.read_state, version: 'company_brain_read.v1' },
  };
  expect(parseCatalogResponse(catalogPageSchema, legacy).schema_version).toBe(
    'company_brain_catalog.v1'
  );
  expect(
    catalogPageSchema.safeParse({ ...catalog, schema_version: 'company_brain_catalog.v1' }).success
  ).toBe(false);
  request.mockResolvedValueOnce(legacy);
  await expect(fetchWikiCatalog()).rejects.toBeInstanceOf(CatalogProtocolError);
  request.mockResolvedValueOnce({
    ...reader,
    links: {
      ...reader.links,
      read_state: { ...reader.links.read_state, version: 'company_brain_read.v1' },
    },
  });
  await expect(fetchWikiCatalogPage(reader.entry.page_key)).rejects.toBeInstanceOf(
    CatalogProtocolError
  );
});

it('fails reserved malformed addresses before transport and keeps valid locators bounded', async () => {
  const key = `entity-ref:v1:${ID}`;
  expect(() => resolveWikiCatalogPage('ENTITY-REF:v1:bad')).toThrow(CatalogProtocolError);
  expect(() => fetchWikiCatalogPage(key + 'x')).toThrow(CatalogProtocolError);
  expect(request).not.toHaveBeenCalled();
  request.mockResolvedValueOnce({
    status: 'incomplete',
    phase: 'verification',
    schema_version: 'company_brain_catalog.v2',
    next_cursor: 'next',
    scope_token: 'next',
  });
  await fetchWikiCatalogPage(key);
  expect(
    new URL(request.mock.calls[0][0], 'https://local.invalid').searchParams.get('page_key')
  ).toBe(key);
});

it('parses a page type on a catalog entry and refuses an unknown group or behaviour', async () => {
  // A typed page keeps its BusinessType (`unclassified` here) and adds the page type on top;
  // the strict object must accept that, and must reject a group or behaviour it does not know
  // rather than letting the page fall silently into Unclassified.
  const typed: CatalogEntry = {
    ...entry,
    classification: {
      ...entry.classification,
      type: 'unclassified',
      filing: { state: 'classified', folder: null, basis: 'native_type' },
      brain_type: { key: 'icp', label: 'ICP', group: 'market', behaviour: 'evergreen' },
    },
  };
  expect(catalogEntrySchema.safeParse(typed).success).toBe(true);
  // Absent stays legal: every page written before the page types existed must still parse.
  expect(catalogEntrySchema.safeParse(entry).success).toBe(true);
  for (const brain_type of [
    { key: 'icp', label: 'ICP', group: 'markets', behaviour: 'evergreen' },
    { key: 'icp', label: 'ICP', group: 'market', behaviour: 'frequently' },
    { key: 'icp', label: 'ICP', group: 'market' },
    { key: '', label: 'ICP', group: 'market', behaviour: 'evergreen' },
    { key: 'icp', label: 'ICP', group: 'Company', behaviour: 'evergreen' },
  ])
    expect(
      catalogEntrySchema.safeParse({
        ...typed,
        classification: { ...typed.classification, brain_type },
      }).success
    ).toBe(false);

  request.mockResolvedValueOnce({
    ...catalog,
    entries: [
      {
        ...typed,
        classification: {
          ...typed.classification,
          brain_type: { key: 'icp', label: 'ICP', group: 'markets', behaviour: 'evergreen' },
        },
      },
    ],
  });
  await expect(fetchWikiCatalog()).rejects.toBeInstanceOf(CatalogProtocolError);
});
