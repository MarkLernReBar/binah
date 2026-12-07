import { z } from 'zod';
import { ApiClientError, requestJson } from '@/data/apiClient';
import {
  batchLinkRequestSchema,
  entityPageReferenceSchema,
  catalogPageSchema,
  catalogQuerySchema,
  historyPageSchema,
  linkPageSchema,
  readerResultSchema,
  recentChangePageSchema,
  resolutionSchema,
  revisionRefSchema,
  type CatalogQuery,
  type ReadState,
  type PageReadState,
  type RevisionRef,
} from './wikiCatalogContracts';
import { libraryGraphPageSchema } from './wikiLibraryGraphContracts';
import { librarySearchSchema, type LibrarySearch } from './wikiLibrarySearchContracts';
import { graphPreviewSchema } from './wikiGraphPreviewContracts';
import { pageNeighborsSchema } from './wikiPageNeighborsContracts';

const ROOT = '/organization-knowledge/wiki/catalog/';

export class CatalogProtocolError extends Error {
  constructor(path: string) {
    super(`Invalid Company Brain response at ${path}`);
    this.name = 'CatalogProtocolError';
  }
}

export function parseCatalogResponse<T>(schema: z.ZodType<T>, value: unknown): T {
  const result = schema.safeParse(value);
  if (!result.success) {
    // Only a schema path crosses the error boundary, never response values.
    const path = result.error.issues[0]?.path;
    throw new CatalogProtocolError(path?.length ? path.map(String).join('.') : 'response');
  }
  return result.data;
}

/** Reserved grammar is classified without throwing; validation stays in the read error boundary. */
export function isEntityReferenceAddress(value: string): boolean {
  return value.toLowerCase().startsWith('entity-ref:');
}

function validateReferenceAddress(value: string): void {
  if (isEntityReferenceAddress(value) && !entityPageReferenceSchema.safeParse(value).success)
    throw new CatalogProtocolError('request.page_key');
}

function referenceResponse<T>(schema: z.ZodType<T>, value: unknown): T {
  const result = parseCatalogResponse(schema, value);
  const state = z.object({ version: z.literal('company_brain_read.v2') }).passthrough();
  const marker = z
    .object({
      schema_version: z.literal('company_brain_catalog.v2').optional(),
      status: z.string().optional(),
      read_state: state.optional(),
    })
    .passthrough()
    .safeParse(value);
  if (
    !marker.success ||
    (marker.data.status === 'incomplete'
      ? marker.data.schema_version !== 'company_brain_catalog.v2'
      : !marker.data.read_state)
  )
    throw new CatalogProtocolError('identity_format');
  if (
    marker.data.status === 'readable' &&
    !z
      .object({
        links: z.object({ read_state: state }).passthrough(),
      })
      .passthrough()
      .safeParse(value).success
  )
    throw new CatalogProtocolError('links.identity_format');
  return result;
}

export type CatalogRequestOptions = {
  signal?: AbortSignal;
  expectedState?: ReadState | { scope_token: string };
};

async function get<T>(
  suffix: string,
  params: URLSearchParams,
  schema: z.ZodType<T>,
  options: CatalogRequestOptions
): Promise<T> {
  const headers: Record<string, string> = { 'X-Knowledge-Identity-Format': 'reference.v1' };
  if (options.expectedState) headers['X-Knowledge-Read-State'] = options.expectedState.scope_token;
  const value = await requestJson<unknown>(`${ROOT}${suffix}?${params.toString()}`, {
    method: 'GET',
    signal: options.signal,
    headers,
  });
  return referenceResponse(schema, value);
}

export function fetchWikiCatalog(
  query: CatalogQuery = {},
  options: CatalogRequestOptions & { cursor?: string } = {}
) {
  const parsed = catalogQuerySchema.parse(query);
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(parsed)) {
    if (value !== null && value !== '') params.set(key, String(value));
  }
  if (options.cursor) params.set('cursor', options.cursor);
  return get('', params, catalogPageSchema, options);
}

export function resolveWikiCatalogPage(
  address: string,
  addressKind: 'page_key' | 'wiki_subject' | 'claim_revision' | 'brain_slug' = 'page_key',
  options: CatalogRequestOptions & { cursor?: string } = {}
) {
  validateReferenceAddress(address);
  const params = new URLSearchParams({ op: 'resolve', address_kind: addressKind, address });
  if (options.cursor) params.set('cursor', options.cursor);
  return get('pages/', params, resolutionSchema, options);
}

export function fetchWikiCatalogPage(
  pageKey: string,
  options: CatalogRequestOptions & { revision?: RevisionRef; cursor?: string } = {}
) {
  validateReferenceAddress(pageKey);
  const params = new URLSearchParams({ op: 'read', page_key: pageKey });
  if (options.revision)
    params.set('revision', JSON.stringify(revisionRefSchema.parse(options.revision)));
  if (options.cursor) params.set('cursor', options.cursor);
  return get('pages/', params, readerResultSchema, options);
}

export function fetchWikiCatalogHistory(
  pageKey: string,
  options: CatalogRequestOptions & {
    claimRevisionId?: string;
    limit?: number;
    cursor?: string;
  } = {}
) {
  const params = new URLSearchParams({ op: 'history', page_key: pageKey });
  if (options.claimRevisionId) params.set('claim_revision_id', options.claimRevisionId);
  if (options.limit !== undefined) params.set('limit', String(options.limit));
  if (options.cursor) params.set('cursor', options.cursor);
  return get('pages/', params, historyPageSchema, options);
}

export function fetchWikiCatalogChanges(
  options: CatalogRequestOptions & { limit?: number; cursor?: string } = {}
) {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set('limit', String(options.limit));
  if (options.cursor) params.set('cursor', options.cursor);
  return get('changes/', params, recentChangePageSchema, options);
}

export function fetchWikiCatalogLinks(
  pageKeys: string[],
  options: CatalogRequestOptions & {
    limit?: number;
    cursor?: string;
    depth?: 1 | 2;
    direction?: 'outgoing' | 'incoming' | 'graph';
    sourceStates?: PageReadState[];
  } = {}
) {
  if (options.sourceStates) {
    const body = batchLinkRequestSchema.parse({
      sources: options.sourceStates,
      direction: options.direction ?? 'outgoing',
      depth: options.depth ?? 1,
      limit: options.limit ?? 100,
      cursor: options.cursor ?? null,
    });
    if (JSON.stringify(pageKeys) !== JSON.stringify(body.sources.map(source => source.page_key)))
      throw new CatalogProtocolError('request.sources');
    const serialized = JSON.stringify(body);
    if (new TextEncoder().encode(serialized).length > 1024 * 1024)
      throw new CatalogProtocolError('request.sources');
    const headers: Record<string, string> = { 'X-Knowledge-Identity-Format': 'reference.v1' };
    if (options.expectedState)
      headers['X-Knowledge-Read-State'] = options.expectedState.scope_token;
    return requestJson<unknown>(`${ROOT}links/`, {
      method: 'POST',
      body: serialized,
      headers,
      signal: options.signal,
    }).then(value => referenceResponse(linkPageSchema, value));
  }
  if (pageKeys.length !== 1) throw new CatalogProtocolError('request.sources');
  const params = new URLSearchParams({ page_key: pageKeys[0] });
  if (options.limit !== undefined) params.set('limit', String(options.limit));
  if (options.cursor) params.set('cursor', options.cursor);
  if (options.depth !== undefined) params.set('depth', String(options.depth));
  if (options.direction) params.set('direction', options.direction);
  return get('links/', params, linkPageSchema, options);
}

/**
 * One window of the whole-library graph. The only query parameter is `cursor`; `limit`
 * stays at the server default so the chain's query hash is stable, and the sidebar
 * search never reaches this read. A continuation sends the read-state header equal to
 * its cursor; the first request sends no header.
 */
export function fetchWikiLibraryGraph(options: { signal?: AbortSignal; cursor?: string } = {}) {
  const params = new URLSearchParams();
  if (options.cursor) params.set('cursor', options.cursor);
  return get('graph/', params, libraryGraphPageSchema, {
    signal: options.signal,
    expectedState: options.cursor ? { scope_token: options.cursor } : undefined,
  });
}

/**
 * The bounded aggregate graph read: one response with every drawable label and edge the
 * caps allow. It is what the canvas paints first; the cursor-paged walk above stays for
 * progressive enrichment and is never a prerequisite for a first paint.
 *
 * The payload carries no read state, so it goes through the plain request path rather
 * than `get`, which insists on a collection read-state marker.
 *
 * `fold=bulk` is opt-in on the wire and ignored by a backend that predates it, so the
 * request asks for folding and, on a refusal of that one parameter only, asks again
 * without it. The retry exists because a backend whose query validator rejects unknown
 * keys answers 400 rather than today's payload: without the fallback a frontend released
 * first would lose the first paint it has today. A cancel is not a refusal and is never
 * retried.
 */
export async function fetchWikiGraphPreview(
  options: { signal?: AbortSignal } = {}
): Promise<import('./wikiGraphPreviewContracts').GraphPreview> {
  const request = async (fold: boolean) => {
    const params = new URLSearchParams();
    if (fold) params.set('fold', 'bulk');
    const suffix = params.toString() ? `graph/preview/?${params.toString()}` : 'graph/preview/';
    const value = await requestJson<unknown>(`${ROOT}${suffix}`, {
      method: 'GET',
      signal: options.signal,
      headers: { 'X-Knowledge-Identity-Format': 'reference.v1' },
    });
    return parseCatalogResponse(graphPreviewSchema, value);
  };
  try {
    return await request(true);
  } catch (error) {
    if (!(error instanceof ApiClientError) || error.status !== 400) throw error;
    if (options.signal?.aborted) throw error;
    return request(false);
  }
}

/**
 * The page-scoped neighbor read: which pages this one connects to, with each neighbor's
 * identity, its own label and the relationship kind.
 *
 * It is a plain bounded GET (no read-state marker, no cursor): the answer is one page's
 * neighborhood, capped, and the payload states the population whenever a cap bit. A
 * refusal is the caller's to name -- it never degrades into an empty list, because an
 * empty list beside a stated count is exactly the defect this read closes.
 */
export async function fetchWikiPageNeighbors(
  pageKey: string,
  options: { signal?: AbortSignal; limit?: number; depth?: 1 | 2 } = {}
): Promise<import('./wikiPageNeighborsContracts').PageNeighbors> {
  // A semantic identity is a valid address here, so only a malformed reference (the
  // reserved `entity-ref:` grammar) is refused before the request leaves.
  validateReferenceAddress(pageKey);
  const params = new URLSearchParams({ page_key: pageKey });
  if (options.limit !== undefined) params.set('limit', String(options.limit));
  // One hop is the page's own edges; two adds the pages those edges hold, which is where
  // the entities behind a stated count usually live.
  if (options.depth !== undefined) params.set('depth', String(options.depth));
  const value = await requestJson<unknown>(`${ROOT}graph/neighbors/?${params.toString()}`, {
    method: 'GET',
    signal: options.signal,
    headers: { 'X-Knowledge-Identity-Format': 'reference.v1' },
  });
  return parseCatalogResponse(pageNeighborsSchema, value);
}

/**
 * The whole-library search: the best matches from every page the reader may open, found by
 * name, by partial memory, by a close spelling or by meaning. A plain bounded GET with no
 * cursor, so it never answers with a window; the reply states what it looked through.
 */
export async function fetchWikiLibrarySearch(
  q: string,
  options: { signal?: AbortSignal; limit?: number } = {}
): Promise<LibrarySearch> {
  const params = new URLSearchParams({ q: q.trim() });
  if (options.limit !== undefined) params.set('limit', String(options.limit));
  const value = await requestJson<unknown>(`${ROOT}search/?${params.toString()}`, {
    method: 'GET',
    signal: options.signal,
    headers: { 'X-Knowledge-Identity-Format': 'reference.v1' },
  });
  return parseCatalogResponse(librarySearchSchema, value);
}
