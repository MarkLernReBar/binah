import { ApiClientError, requestJson } from '@/data/apiClient';
import {
  CSRF_SEND_FAILED_USER_MESSAGE,
  csrfFailureClass,
  PERMISSION_DENIED_USER_MESSAGE,
  readThrownErrorMessage,
} from '@/data/httpErrors';

import type {
  WikiArticleLinkRow,
  WikiArticlePayload,
  WikiBacklinksPayload,
  WikiCorrectionPayload,
  WikiCorrectionRequest,
  WikiIndexPayload,
  WikiNeighborhoodPayload,
  WikiNodeKind,
  WikiPageKind,
  WikiPagePayload,
  WikiRevisionDiffLine,
  WikiRevisionDiffPayload,
  WikiRevisionListPayload,
  WikiRevisionRow,
  WikiSubjectSummary,
} from './wikiContracts';

/**
 * Typed fetchers for the governed knowledge wiki (slice 2.2 routes, PR #1792).
 * Route spellings are verbatim from `backend/organization_knowledge/urls.py`;
 * `subject_key` values carry colons (`entity:account:acme`), so every subject
 * segment is encoded before it enters the path (the `<path:>` converter decodes
 * `%2F` back into key slashes server-side).
 *
 * Envelopes are parsed, never cast: `parseWikiPagePayload` is the tolerant
 * reader and the widening seam for future page kinds (slices 2/3). A kind the
 * client does not know fails loud with the widening point named — better a
 * loud refusal than a page that silently renders the wrong shape.
 */

export function wikiSubjectPath(subjectKey: string): string {
  return `/organization-knowledge/wiki/pages/${encodeURIComponent(subjectKey)}/`;
}

export async function fetchWikiIndex(
  options: { offset?: number; limit?: number; kind?: WikiNodeKind } = {}
) {
  const params = new URLSearchParams();
  if (options.offset) params.set('offset', String(options.offset));
  if (options.limit) params.set('limit', String(options.limit));
  if (options.kind) params.set('kind', options.kind);
  const query = params.toString();
  return parseWikiIndexPayload(
    await requestJson<unknown>(`/organization-knowledge/wiki/index/${query ? `?${query}` : ''}`)
  );
}

export async function fetchWikiPage(subjectKey: string): Promise<WikiPagePayload> {
  return parseWikiPagePayload(await requestJson<unknown>(wikiSubjectPath(subjectKey)));
}

/**
 * The substrate rejects a create-intent PUT on an occupied canonical key with
 * 409 + `existing_page {subject_key, title}` (bus ack #507, PR #1932) — the
 * authoritative race-closer behind the client probe. Carries the existing
 * page so the UI can offer "open it" instead of overwriting.
 */
export class WikiCreateConflictError extends Error {
  existingPage: { subjectKey: string; title: string };

  constructor(message: string, existingPage: { subjectKey: string; title: string }) {
    super(message);
    this.name = 'WikiCreateConflictError';
    this.existingPage = existingPage;
  }
}

/**
 * A stale edit: the PUT carried `expected_current_revision` (the read
 * receipt) and the page moved underneath the editor (PR #1932 answers 409,
 * never overwrites). The draft belongs to the user and must survive.
 */
export class WikiStaleEditError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'WikiStaleEditError';
  }
}

function readExistingPage(payload: unknown, fallback: { subjectKey: string; title: string }) {
  if (payload && typeof payload === 'object' && !Array.isArray(payload)) {
    const row = (payload as Record<string, unknown>).existing_page;
    if (row && typeof row === 'object' && !Array.isArray(row)) {
      const record = row as Record<string, unknown>;
      const subjectKey =
        typeof record.subject_key === 'string' ? record.subject_key : fallback.subjectKey;
      const title = typeof record.title === 'string' && record.title ? record.title : fallback.title;
      return { subjectKey, title };
    }
  }
  return fallback;
}

/**
 * Upsert one markdown page (`wiki_article`) — create-if-missing — against the
 * seam pinned with the substrate worker: `PUT wiki/pages/<subject_key>/`
 * `{"title", "body"}` returning the same `wiki_article` envelope GET serves
 * read-your-writes. The response `subject_key` is authoritative (the server
 * canonicalizes); callers must re-key from it rather than assuming the request
 * key.
 *
 * `createIntent` sends `expected_current_revision: null` and
 * `expectedCurrentRevision` sends the read-receipt token (PR #1932): the
 * server 409s instead of overwriting when the canonical key already has a
 * live page (create race) or the page moved under the editor (stale edit).
 * Neither guard is a permission to write blind — a 404/405 here means the
 * substrate route is not deployed yet and must fail loud through
 * `readThrownErrorMessage`; never fake persistence.
 */
export async function saveWikiPage(
  subjectKey: string,
  page: { title: string; body: string },
  options: { createIntent?: boolean; expectedCurrentRevision?: string } = {}
): Promise<WikiArticlePayload> {
  const createIntent = options.createIntent === true;
  const revisionToken = options.expectedCurrentRevision;
  const guard =
    createIntent
      ? { expected_current_revision: null }
      : revisionToken
        ? { expected_current_revision: revisionToken }
        : {};
  try {
    const raw = await requestJson<unknown>(wikiSubjectPath(subjectKey), {
      method: 'PUT',
      body: JSON.stringify({ title: page.title, body: page.body, ...guard }),
    });
    return parseWikiArticlePayload(raw);
  } catch (error) {
    if (error instanceof ApiClientError && error.status === 409) {
      if (createIntent) {
        throw new WikiCreateConflictError(
          'page already exists',
          readExistingPage(error.payload, { subjectKey, title: page.title })
        );
      }
      throw new WikiStaleEditError('page changed while editing');
    }
    throw error;
  }
}

/**
 * The substrate serves GET read-your-writes and never 404s an article key:
 * a never-created key comes back as an empty shell echoing the requested key
 * (bus ack #502). That shell is NOT an existing page — treating it as one
 * would block every create. A shell is `wiki_article` with no title and no
 * body (title may echo the key). Snapshot-kind pages are always material.
 */
export function isArticleShell(page: WikiPagePayload): boolean {
  if (page.kind !== 'wiki_article') return false;
  const title = page.title.trim();
  return page.body.trim().length === 0 && (title.length === 0 || title === page.subject_key);
}

/**
 * Existence probe for create flows. `PUT` is an upsert, so a create must never
 * reach it blind: null means the key is free (absent or empty shell); a hit
 * means the caller must open or edit the existing page instead of overwriting
 * it. Any other failure rethrows — a probe outage is not permission to write.
 */
export async function probeWikiPage(subjectKey: string): Promise<WikiPagePayload | null> {
  try {
    const page = await fetchWikiPage(subjectKey);
    return isArticleShell(page) ? null : page;
  } catch (error) {
    if (error instanceof ApiClientError && error.status === 404) return null;
    throw error;
  }
}

/** Bare canonical slug for a new article key (server may canonicalize further). */
export function articleSubjectKeyFromTitle(title: string): string {
  const slug = title
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  if (!slug) return 'untitled';
  // Reserved-prefix escape (wiki-subject-slugs.v1): a new article must never
  // mint a key whose slug would shadow a graph kind namespace.
  if (RESERVED_SLUG_PREFIXES.some(prefix => slug.startsWith(prefix))) {
    return `article-${slug}`;
  }
  return slug;
}

const RESERVED_SLUG_PREFIXES = ['concept-', 'cluster-', 'entity-', 'playbook-', 'motion-brief-'];

function kebab(value: string): string {
  return value
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
}

/**
 * Article-namespace identity form (wiki-subject-slugs.v1): `article:<slug>`
 * and a URL-safe bare slug are their own canonical URL slug, with the
 * reserved-prefix escape. A bare string that already starts with a reserved
 * kind prefix (or `article-`) IS a canonical slug and passes through — this
 * function must never rewrite `entity-acme` to `article-entity-acme`.
 */
export function articleNamespaceSlug(subjectKey: string): string | null {
  const text = subjectKey.trim();
  if (!text) return null;
  const bare = text.toLowerCase().startsWith('article:') ? text.slice('article:'.length) : text;
  const slug = kebab(bare);
  if (!slug) return null;
  if (RESERVED_SLUG_PREFIXES.some(prefix => slug.startsWith(prefix))) {
    return text.includes(':') ? `article-${slug}` : slug;
  }
  if (slug.startsWith('article-')) return slug;
  return slug;
}

/**
 * The pinned client mirror of `subject_slug_for` (docs/contracts/
 * organization-knowledge/wiki-subject-slugs.md): the fallback for wire keys the
 * map has not seen — legacy key-form URLs and fresh save responses. The
 * server-emitted pair always wins. `motion_brief:<uuid>` needs a display name;
 * without one this returns null and callers fail loud rather than leak a UUID
 * (the server's hash fallback is the authority there).
 */
export function subjectSlugForKey(subjectKey: string, displayName?: string): string | null {
  const text = subjectKey.trim();
  if (!text) return null;
  const lowered = text.toLowerCase();
  if (!text.includes(':') && !lowered.startsWith('article:')) {
    // Bare form: either a canonical slug (reserved-prefixed) or an article key.
    return articleNamespaceSlug(text);
  }
  const kindByPrefix: Array<[string, string]> = [
    ['claim_type:', 'concept'],
    ['object_type:', 'cluster'],
    ['entity:', 'entity'],
    ['playbook:', 'playbook'],
    ['motion_brief:', 'motion-brief'],
  ];
  for (const [prefix, kind] of kindByPrefix) {
    if (lowered.startsWith(prefix)) {
      const rest = text.slice(prefix.length);
      if (kind === 'entity') {
        const part = kebab(rest.split(':').pop() ?? rest);
        return part ? `${kind}-${part}` : null;
      }
      if (kind === 'motion-brief') {
        const residue = (displayName ?? '').replace(/^\s*motion\s+brief\s*[:\-–—]*\s*/i, '');
        const part = kebab(residue);
        const unusable =
          !part ||
          /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(part) ||
          residue.includes(':');
        return unusable ? null : `${kind}-${part}`;
      }
      const part = kebab(rest);
      return part ? `${kind}-${part}` : null;
    }
  }
  return articleNamespaceSlug(text);
}

/**
 * The URL slug for one subject: the server-emitted pair when present (and
 * remembered for the session), else the pinned slug rule, else null — never a
 * raw `subject_key` or UUID.
 */
export function resolveSubjectSlug(
  slugByKey: Map<string, string>,
  subjectKey: string,
  serverSlug?: string | null
): string | null {
  const emitted = serverSlug?.trim();
  if (emitted) {
    slugByKey.set(subjectKey, emitted);
    return emitted;
  }
  const remembered = slugByKey.get(subjectKey);
  if (remembered) return remembered;
  const derived = subjectSlugForKey(subjectKey);
  if (derived) {
    // Remember real key->slug pairs only; a canonical slug passes through
    // without polluting the map as its own "key".
    if (subjectKey.includes(':') || derived !== subjectKey) {
      slugByKey.set(subjectKey, derived);
    }
    return derived;
  }
  return null;
}

/** Remember every server-emitted (key, slug) pair a payload carries. */
export function collectSubjectSlugs(
  slugByKey: Map<string, string>,
  rows: Array<{ subject_key?: string; subject_slug?: string | null }>
): void {
  for (const row of rows) {
    if (row.subject_key && row.subject_slug) {
      slugByKey.set(row.subject_key, row.subject_slug);
    }
  }
}

export const WIKI_SAVE_UNSUPPORTED_COPY =
  "This page can't be saved here yet — your draft is safe.";
export const WIKI_READ_FAILED_COPY = "We couldn't load that page just now.";

/** Two sentences, punctuated — never a raw `detail` glued to recovery copy. */
export function joinSentences(primary: string, trailing: string): string {
  const stop = (text: string): string => {
    const trimmed = text.trim();
    return /[.!?]$/.test(trimmed) ? trimmed : `${trimmed}.`;
  };
  return `${stop(primary)} ${stop(trailing)}`;
}

/** Revision history for one article, newest first. */
export async function fetchWikiRevisions(
  subjectKey: string,
  options: { offset?: number; limit?: number } = {}
): Promise<WikiRevisionListPayload> {
  const params = new URLSearchParams();
  if (options.offset) params.set('offset', String(options.offset));
  if (options.limit) params.set('limit', String(options.limit));
  const query = params.toString();
  return parseWikiRevisionListPayload(
    await requestJson<unknown>(`${wikiSubjectPath(subjectKey)}revisions/${query ? `?${query}` : ''}`)
  );
}

/** Line diff between two revisions of one article. */
export async function fetchWikiRevisionDiff(
  subjectKey: string,
  fromRevisionId: string,
  toRevisionId: string
): Promise<WikiRevisionDiffPayload> {
  const params = new URLSearchParams({ from: fromRevisionId, to: toRevisionId });
  return parseWikiRevisionDiffPayload(
    await requestJson<unknown>(`${wikiSubjectPath(subjectKey)}revisions/diff/?${params.toString()}`)
  );
}

/**
 * Restore an old revision as a NEW revision. `expectedCurrentRevisionId` is the
 * revision the caller saw as current: the server 409s with its own plain-language
 * copy if the page moved (or the revision is already current).
 */
export async function restoreWikiRevision(
  subjectKey: string,
  revisionId: string,
  options: { expectedCurrentRevisionId: string; reason?: string }
): Promise<WikiArticlePayload> {
  return parseWikiArticlePayload(
    await requestJson<unknown>(
      `${wikiSubjectPath(subjectKey)}revisions/${encodeURIComponent(revisionId)}/restore/`,
      {
        method: 'POST',
        body: JSON.stringify({
          expected_current_revision_id: options.expectedCurrentRevisionId,
          reason: options.reason ?? '',
        }),
      }
    )
  );
}

/** Restore refusal copy: 403 is the permission copy, 409 and the rest keep the server's own words. */
export function wikiRestoreErrorCopy(error: unknown): string {
  if (error instanceof ApiClientError && error.status === 403) {
    return PERMISSION_DENIED_USER_MESSAGE;
  }
  return readThrownErrorMessage(error, 'The page could not be restored. Nothing was changed.');
}

/**
 * Save-path copy by status+context. Never prints `detail` verbatim: 405 is
 * the unsupported-write seam, CSRF is the honest send-failure (from the shared
 * mapper), 403 is the permission copy, everything else keeps the caller's
 * fallback with the draft reassurance.
 */
export function wikiSaveErrorCopy(error: unknown, fallback: string): string {
  if (error instanceof ApiClientError) {
    if (error.status === 405) return WIKI_SAVE_UNSUPPORTED_COPY;
    if (csrfFailureClass(error.payload)) return CSRF_SEND_FAILED_USER_MESSAGE;
    if (error.status === 403) return PERMISSION_DENIED_USER_MESSAGE;
  }
  return joinSentences(readThrownErrorMessage(error, fallback), 'Your draft is still here — try again.');
}

/** Read-path copy by status+context: translated 404/405, never raw `detail`. */
export function wikiReadErrorCopy(error: unknown, trailing: string): string {
  const status = error instanceof ApiClientError ? error.status : null;
  const primary =
    status === 404 || status === 405
      ? WIKI_READ_FAILED_COPY
      : readThrownErrorMessage(error, 'This could not be read.');
  return joinSentences(primary, trailing);
}

/**
 * One bounded lane for the backlinks reads. The whole-map edge composition
 * fans out one read per loaded subject (the grant-filtered snapshot edge rows
 * per subject union into the map's edge set), so the lane keeps a 50-subject
 * map to a handful of in-flight requests instead of one burst per subject.
 */
export const BACKLINK_FANOUT_CONCURRENCY = 6;

let backlinksInFlight = 0;
const backlinksWaiters: Array<() => void> = [];

async function withBacklinksLane<T>(run: () => Promise<T>): Promise<T> {
  while (backlinksInFlight >= BACKLINK_FANOUT_CONCURRENCY) {
    await new Promise<void>(resolve => backlinksWaiters.push(resolve));
  }
  backlinksInFlight += 1;
  try {
    return await run();
  } finally {
    backlinksInFlight -= 1;
    backlinksWaiters.shift()?.();
  }
}

export async function fetchWikiBacklinks(
  subjectKey: string,
  options: { offset?: number; limit?: number } = {}
): Promise<WikiBacklinksPayload> {
  const params = new URLSearchParams();
  if (options.offset) params.set('offset', String(options.offset));
  if (options.limit) params.set('limit', String(options.limit));
  const query = params.toString();
  return withBacklinksLane(() =>
    requestJson<WikiBacklinksPayload>(
      `/organization-knowledge/wiki/pages/${encodeURIComponent(subjectKey)}/backlinks/${query ? `?${query}` : ''}`
    )
  );
}

export async function fetchWikiNeighborhood(
  nodeId: string,
  options: { depth?: number; nodeCap?: number } = {}
): Promise<WikiNeighborhoodPayload> {
  const params = new URLSearchParams();
  if (options.depth) params.set('depth', String(options.depth));
  if (options.nodeCap) params.set('node_cap', String(options.nodeCap));
  const query = params.toString();
  return requestJson<WikiNeighborhoodPayload>(
    `/organization-knowledge/graph/neighborhood/${encodeURIComponent(nodeId)}/${query ? `?${query}` : ''}`
  );
}

export async function postWikiCorrection(
  subjectKey: string,
  correction: WikiCorrectionRequest
): Promise<WikiCorrectionPayload> {
  return requestJson<WikiCorrectionPayload>(
    `/organization-knowledge/wiki/pages/${encodeURIComponent(subjectKey)}/corrections/`,
    {
      method: 'POST',
      body: JSON.stringify({
        note: correction.note,
        flagged_claim: correction.flagged_claim ?? '',
      }),
    }
  );
}

const KNOWN_PAGE_KINDS: readonly WikiPageKind[] = [
  'entity',
  'concept',
  'cluster',
  'playbook',
  'motion_brief',
  'wiki_article',
];

const KNOWN_NODE_KINDS: readonly WikiNodeKind[] = [
  'concept',
  'entity',
  'playbook',
  'motion_brief',
  'wiki_article',
];

function readRecord(raw: unknown, what: string): Record<string, unknown> {
  if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) {
    throw new Error(`wiki payload: ${what} must be an object`);
  }
  return raw as Record<string, unknown>;
}

function readStringField(row: Record<string, unknown>, field: string, what: string): string {
  const value = row[field];
  if (typeof value !== 'string') {
    throw new Error(`wiki payload: ${what}.${field} must be a string`);
  }
  return value;
}

function readNullableStringField(
  row: Record<string, unknown>,
  field: string,
  what: string
): string | null {
  const value = row[field];
  if (value === null || value === undefined) return null;
  if (typeof value !== 'string') {
    throw new Error(`wiki payload: ${what}.${field} must be a string or null`);
  }
  return value;
}

function readBooleanField(row: Record<string, unknown>, field: string, what: string): boolean {
  const value = row[field];
  if (typeof value !== 'boolean') {
    throw new Error(`wiki payload: ${what}.${field} must be a boolean`);
  }
  return value;
}

function readArrayField(row: Record<string, unknown>, field: string, what: string): unknown[] {
  const value = row[field];
  if (!Array.isArray(value)) {
    throw new Error(`wiki payload: ${what}.${field} must be an array`);
  }
  return value;
}

function parseArticleLinkRow(raw: unknown, what: string): WikiArticleLinkRow {
  const row = readRecord(raw, what);
  return {
    subject_key: readStringField(row, 'subject_key', what),
    display_name: readStringField(row, 'display_name', what),
    exists: readBooleanField(row, 'exists', what),
  };
}

/** Parse the pinned `wiki_article` envelope exactly; unknown extra keys pass through. */
export function parseWikiArticlePayload(raw: unknown): WikiArticlePayload {
  const row = readRecord(raw, 'wiki_article');
  const kind = readStringField(row, 'kind', 'wiki_article');
  if (kind !== 'wiki_article') {
    throw new Error(`wiki payload: expected kind "wiki_article", got ${JSON.stringify(kind)}`);
  }
  return {
    kind: 'wiki_article',
    subject_key: readStringField(row, 'subject_key', 'wiki_article'),
    ...(typeof row.subject_slug === 'string' && row.subject_slug.trim()
      ? { subject_slug: row.subject_slug.trim() }
      : {}),
    title: readStringField(row, 'title', 'wiki_article'),
    body: readStringField(row, 'body', 'wiki_article'),
    links: readArrayField(row, 'links', 'wiki_article').map((entry, position) =>
      parseArticleLinkRow(entry, `wiki_article.links[${position}]`)
    ),
    node_id: readNullableStringField(row, 'node_id', 'wiki_article'),
    snapshot_as_of: readNullableStringField(row, 'snapshot_as_of', 'wiki_article'),
    ...(row.can_edit === undefined ? {} : { can_edit: readBooleanField(row, 'can_edit', 'wiki_article') }),
    ...(row.receipt && typeof row.receipt === 'object' ? { receipt: row.receipt } : {}),
  };
}

function readNumberField(row: Record<string, unknown>, field: string, what: string): number {
  const value = row[field];
  if (typeof value !== 'number' || !Number.isFinite(value)) {
    throw new Error(`wiki payload: ${what}.${field} must be a number`);
  }
  return value;
}

function parseRevisionRow(raw: unknown, what: string): WikiRevisionRow {
  const row = readRecord(raw, what);
  return {
    revision_id: readStringField(row, 'revision_id', what),
    revision_number: readNumberField(row, 'revision_number', what),
    author: readStringField(row, 'author', what),
    created_at: readStringField(row, 'created_at', what),
    reason: readStringField(row, 'reason', what),
    is_current: readBooleanField(row, 'is_current', what),
  };
}

function parseRevisionDetailRow(raw: unknown, what: string) {
  const row = readRecord(raw, what);
  const restored = row.restored_from_revision_number;
  if (restored !== null && restored !== undefined && typeof restored !== 'number') {
    throw new Error(`wiki payload: ${what}.restored_from_revision_number must be a number or null`);
  }
  return {
    ...parseRevisionRow(row, what),
    title: readStringField(row, 'title', what),
    restored_from_revision_number: restored ?? null,
  };
}

export function parseWikiRevisionListPayload(raw: unknown): WikiRevisionListPayload {
  const row = readRecord(raw, 'wiki_revisions');
  return {
    subject_key: readStringField(row, 'subject_key', 'wiki_revisions'),
    revisions: readArrayField(row, 'revisions', 'wiki_revisions').map((entry, position) =>
      parseRevisionRow(entry, `wiki_revisions.revisions[${position}]`)
    ),
    total: readNumberField(row, 'total', 'wiki_revisions'),
    offset: readNumberField(row, 'offset', 'wiki_revisions'),
    limit: readNumberField(row, 'limit', 'wiki_revisions'),
  };
}

export function parseWikiRevisionDiffPayload(raw: unknown): WikiRevisionDiffPayload {
  const row = readRecord(raw, 'wiki_revision_diff');
  return {
    subject_key: readStringField(row, 'subject_key', 'wiki_revision_diff'),
    from: parseRevisionDetailRow(row.from, 'wiki_revision_diff.from'),
    to: parseRevisionDetailRow(row.to, 'wiki_revision_diff.to'),
    title_changed: readBooleanField(row, 'title_changed', 'wiki_revision_diff'),
    changed: readBooleanField(row, 'changed', 'wiki_revision_diff'),
    changes: readArrayField(row, 'changes', 'wiki_revision_diff').map((entry, position) => {
      const what = `wiki_revision_diff.changes[${position}]`;
      const change = readRecord(entry, what);
      const op = readStringField(change, 'op', what);
      if (op !== 'equal' && op !== 'delete' && op !== 'insert') {
        throw new Error(`wiki payload: ${what}.op must be equal, delete or insert`);
      }
      const line: WikiRevisionDiffLine = { op, text: readStringField(change, 'text', what) };
      return line;
    }),
  };
}

function parseClaimPageShell(row: Record<string, unknown>, kind: WikiPageKind): void {
  const what = kind;
  readStringField(row, 'subject_key', what);
  readBooleanField(row, 'claims_truncated', what);
  readArrayField(row, 'claims', what);
  readRecord(row.identity, `${what}.identity`);
  readRecord(row.freshness, `${what}.freshness`);
  const relationships = readRecord(row.relationships, `${what}.relationships`);
  readArrayField(relationships, 'in', `${what}.relationships`);
  readArrayField(relationships, 'out', `${what}.relationships`);
  readArrayField(row, 'contradictions_and_invalidations', what);
  readRecord(row.unknowns, `${what}.unknowns`);
  readStringField(row, 'snapshot_as_of', what);
}

/**
 * Tolerant reader for `wiki_page` envelopes. The six known kinds are checked
 * field-by-field before the payload is taken as its declared shape (row
 * interiors pass through); an unrecognized `kind` fails loud naming this seam
 * so slices 2/3 widen deliberately. Extra keys pass through.
 */
export function parseWikiPagePayload(raw: unknown): WikiPagePayload {
  const row = readRecord(raw, 'wiki_page');
  const kind = readStringField(row, 'kind', 'wiki_page');
  if (kind === 'wiki_article') {
    return parseWikiArticlePayload(row);
  }
  if (!KNOWN_PAGE_KINDS.includes(kind as WikiPageKind)) {
    throw new Error(
      `wiki payload: unknown page kind ${JSON.stringify(kind)} — widen wikiContracts.ts and parseWikiPagePayload (slices 2/3 seam)`
    );
  }
  parseClaimPageShell(row, kind as WikiPageKind);
  return row as unknown as WikiPagePayload;
}

/** Subject summaries are checked the same way — no cast on `kind`. */
export function parseWikiIndexPayload(raw: unknown): WikiIndexPayload {
  const row = readRecord(raw, 'wiki_index');
  const subjects = readArrayField(row, 'subjects', 'wiki_index').map((entry, position) => {
    const subject = readRecord(entry, `wiki_index.subjects[${position}]`);
    const kind = readStringField(subject, 'kind', `wiki_index.subjects[${position}]`);
    if (!KNOWN_NODE_KINDS.includes(kind as WikiNodeKind)) {
      throw new Error(
        `wiki payload: unknown node kind ${JSON.stringify(kind)} — widen wikiContracts.ts and parseWikiIndexPayload (slices 2/3 seam)`
      );
    }
    return subject as unknown as WikiSubjectSummary;
  });
  return {
    snapshot_id: readStringField(row, 'snapshot_id', 'wiki_index'),
    snapshot_as_of: readStringField(row, 'snapshot_as_of', 'wiki_index'),
    subjects,
    pagination: readRecord(row.pagination, 'wiki_index.pagination') as unknown as {
      offset: number;
      limit: number;
      has_more: boolean;
    },
    ...(row.receipt && typeof row.receipt === 'object' ? { receipt: row.receipt } : {}),
  };
}

export type KnowledgeNoteScope = 'shared' | 'personal';

export type KnowledgeNoteResult = {
  scope: KnowledgeNoteScope;
  title: string;
  category: string;
};

/**
 * Add knowledge from the editor. A shared note is only proposed: an administrator
 * accepts it in Manage -> Review. A personal note stays in the user's private notepad.
 */
export async function submitKnowledgeNote(note: {
  title: string;
  body: string;
  scope: KnowledgeNoteScope;
  category?: string;
}): Promise<KnowledgeNoteResult> {
  const raw = await requestJson<unknown>('/organization-knowledge/notes/', {
    method: 'POST',
    body: JSON.stringify({
      title: note.title,
      body: note.body,
      scope: note.scope,
      ...(note.category ? { category: note.category } : {}),
    }),
  });
  const row = readRecord(raw, 'knowledge note');
  const scope = readStringField(row, 'scope', 'knowledge note');
  if (scope !== 'shared' && scope !== 'personal') {
    throw new Error('knowledge note: unknown scope');
  }
  return {
    scope,
    title: readStringField(row, 'title', 'knowledge note'),
    category: typeof row.category === 'string' ? row.category : '',
  };
}
