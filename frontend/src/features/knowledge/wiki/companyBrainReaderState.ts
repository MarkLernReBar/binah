import { useEffect } from 'react';
import { useLocation } from 'react-router-dom';
import { z } from 'zod';
import { useAgenticSurface } from '@/data/agenticSurface';
import { CatalogProtocolError } from './wikiCatalogAdapter';
import {
  equalRevision,
  pageReadStateSchema,
  revisionRefSchema,
  type LinkPage,
  type Link,
  type PageReadState,
  type ReaderPage,
  type ReaderResult,
  type Resolution,
  type RevisionRef,
} from './wikiCatalogContracts';

export type HistoricalRevision = Extract<
  RevisionRef,
  { kind: 'accepted_claim' | 'article' | 'native' | 'document' }
>;
export type ReaderDestination =
  | { kind: 'index' | 'recent' | 'graph' }
  | {
      kind: 'page';
      pageKey: string;
      revision: HistoricalRevision | null;
      focusClaim: string | null;
      addressKind?: 'page_key' | 'wiki_subject' | 'claim_revision' | 'brain_slug';
    };
export type PageDestination = Extract<ReaderDestination, { kind: 'page' }>;
export type ReaderPending = Extract<ReaderResult, { status: 'incomplete' }>;
export type VerificationCheckpoint = {
  phase: 'resolve' | 'read';
  selector: PageDestination;
  cursor: string;
  scope_token: string;
};
export type ReaderAttempt = {
  id: number;
  generation: number;
  selector: PageDestination;
  startedAt: number;
  deadline: number;
  requestCount: number;
  controller: AbortController;
  phase: 'resolve' | 'read';
  checkpoint: VerificationCheckpoint | null;
  seenCursors: Set<string>;
};
export type ReaderContext = { pages: LinkPage[]; latest: LinkPage };
export type DocumentWindow = { state: PageReadState; links: LinkPage; contentSummary: string };
export type ReaderDocument = {
  page: ReaderPage;
  windows: DocumentWindow[];
  outgoing?: ReaderContext | null;
};
export type ReaderState = {
  status:
    | 'idle'
    | 'opening'
    /** Stopped early with a longer attempt still available; `continueOpening` offers it. */
    | 'limited'
    /** Stopped, and no further attempt can help: the message names the cause. */
    | 'unreadable'
    | 'cancelled'
    | 'error'
    | 'stale'
    | 'unavailable'
    | 'readable_partial'
    | 'delivery_complete';
  document: ReaderDocument | null;
  message: string;
  busy: boolean;
};
export const EMPTY_READER: ReaderState = {
  status: 'idle',
  document: null,
  message: '',
  busy: false,
};
export const FIRST_READ_REQUESTS = 16;
export const FIRST_READ_MS = 10_000;
/**
 * How many explicit continuations one read may spend. A continuation that restarts the
 * identical race against the identical slow read is an affordance that cannot succeed, so
 * each one doubles this reader's own bound (see `readBudgetMs`), and once the last one is
 * spent the reader reports the page unreadable with its cause instead of offering another
 * identical attempt.
 */
export const READ_CONTINUATIONS = 2;
export const KNOWLEDGE_PATH = '/knowledge';

export const knowledgeDocumentSelectionSchema = z.discriminatedUnion('status', [
  z
    .strictObject({
      status: z.literal('visible'),
      documentId: z.string().min(1).max(700),
      revision: revisionRefSchema,
      readState: pageReadStateSchema,
      contentSummary: z.string().max(400),
      contentComplete: z.boolean(),
    })
    .refine(
      row =>
        row.documentId === row.readState.page_key &&
        equalRevision(row.revision, row.readState.displayed_revision),
      {
        message: 'Selected document must match its visible read binding',
      }
    ),
  z.strictObject({
    status: z.literal('cannot_resolve'),
    reason: z.enum([
      'opening',
      'limited',
      'unreadable',
      'cancelled',
      'error',
      'stale',
      'unavailable',
    ]),
  }),
]);
export type KnowledgeDocumentSelection = z.infer<typeof knowledgeDocumentSelectionSchema>;

export function selectedKnowledgeDocument(
  destination: ReaderDestination,
  state: ReaderState
): KnowledgeDocumentSelection | null {
  if (destination.kind !== 'page') return null;
  const document = state.document;
  if (
    document &&
    ['readable_partial', 'delivery_complete'].includes(state.status) &&
    document.page.entry.page_key === destination.pageKey &&
    (destination.revision
      ? equalRevision(destination.revision, document.page.displayed_revision)
      : document.page.mode === 'current')
  ) {
    const readState = document.windows[0].state;
    return knowledgeDocumentSelectionSchema.parse({
      status: 'visible',
      documentId: document.page.entry.page_key,
      revision: readState.displayed_revision,
      readState,
      contentSummary: document.windows[0].contentSummary,
      contentComplete: document.page.content_window.complete,
    });
  }
  return {
    status: 'cannot_resolve',
    reason:
      knowledgeDocumentSelectionSchema.options[1].shape.reason.safeParse(state.status).data ??
      'opening',
  };
}

/** Register the actual reader, never reconstruct document identity from a route label. */
export function useRegisterKnowledgeDocument(
  destination: ReaderDestination,
  state: ReaderState,
  active: boolean
): void {
  const { registerSurfaceState } = useAgenticSurface();
  const location = useLocation();
  const selection = JSON.stringify(active ? selectedKnowledgeDocument(destination, state) : null);
  const route = `${location.pathname}${location.search}`;
  useEffect(() => {
    if (!active || location.pathname.replace(/\/$/, '') !== KNOWLEDGE_PATH) return;
    const document: KnowledgeDocumentSelection | null = JSON.parse(selection);
    return registerSurfaceState(
      { selection: document ? { knowledgeDocument: document } : {} },
      route
    );
  }, [active, location.pathname, registerSurfaceState, route, selection]);
}
/** The read bound for a first attempt (0) or for the nth continuation. */
export function readBudgetMs(continuations: number): number {
  return FIRST_READ_MS * 2 ** Math.min(Math.max(continuations, 0), READ_CONTINUATIONS);
}
/** The total bound this read has been given across every attempt the reader has run. */
export function spentReadMs(continuations: number): number {
  let total = 0;
  for (let attempt = 0; attempt <= Math.min(continuations, READ_CONTINUATIONS); attempt += 1)
    total += readBudgetMs(attempt);
  return total;
}
/** Why a bounded read stopped short: its deadline, or its verification-request budget. */
export type ReaderLimitCause = 'deadline' | 'requests';
/**
 * What the reader says when it stops early with an attempt left. The copy states what the
 * next attempt changes, because a Continue that repeats the same race is what made a slow
 * page look stuck forever.
 */
export function limitMessage(cause: ReaderLimitCause, continuations: number): string {
  return cause === 'deadline'
    ? `This page is taking longer to open. Continue opening allows ${readBudgetMs(continuations + 1) / 1000} seconds for the same read.`
    : `This page is still confirming what it may show. Continue opening allows ${FIRST_READ_REQUESTS} more requests.`;
}
/** What the reader says once no further attempt can help: the cause, not another button. */
export function unreadableMessage(cause: ReaderLimitCause, continuations: number): string {
  const attempts = continuations + 1;
  return cause === 'deadline'
    ? `This page did not open after ${attempts} attempts over ${spentReadMs(continuations) / 1000} seconds, so this reader cannot show it.`
    : `This page never returned content after ${attempts} attempts of ${FIRST_READ_REQUESTS} requests each, so this reader cannot show it.`;
}

export function historicalRevision(value: RevisionRef | null): HistoricalRevision | null {
  return value && ['accepted_claim', 'article', 'native', 'document'].includes(value.kind)
    ? (value as HistoricalRevision)
    : null;
}
export function destinationKey(destination: ReaderDestination): string {
  return JSON.stringify(destination);
}
/** Canvas positions and views are cached per scope and per graph. */
export function graphCacheKey(...parts: Array<string | number | null>): string {
  return JSON.stringify(parts);
}
export function destinationFromParams(params: URLSearchParams): ReaderDestination {
  const rawKey = params.get('page');
  // Early citation links stored the native UUID before the catalog added its type prefix.
  const key = rawKey && /^[\da-f]{8}(?:-[\da-f]{4}){3}-[\da-f]{12}$/i.test(rawKey)
    ? `brain:${rawKey}`
    : rawKey;
  const rawRevision = params.get('revision');
  let revision: HistoricalRevision | null = null;
  if (rawRevision) {
    try {
      const parsed = revisionRefSchema.safeParse(JSON.parse(rawRevision));
      if (!parsed.success || !historicalRevision(parsed.data)) throw new Error('Invalid revision');
      revision = historicalRevision(parsed.data);
    } catch {
      throw new CatalogProtocolError('navigation.revision');
    }
  }
  if (key) return { kind: 'page', pageKey: key, revision, focusClaim: params.get('focus_claim') };
  const claim = params.get('claim');
  if (claim && !['review', 'profiles', 'sources'].includes(params.get('view') ?? '')) {
    if (revision && (revision.kind !== 'accepted_claim' || revision.revision_id !== claim))
      throw new CatalogProtocolError('navigation.claim');
    return {
      kind: 'page',
      pageKey: claim,
      revision,
      focusClaim: claim,
      addressKind: 'claim_revision',
    };
  }
  const subject = params.get('wiki_subject');
  if (subject)
    return {
      kind: 'page',
      pageKey: subject,
      revision,
      focusClaim: params.get('focus_claim'),
      addressKind: 'wiki_subject',
    };
  const slug = params.get('brain_slug');
  if (slug)
    return {
      kind: 'page',
      pageKey: slug,
      revision,
      focusClaim: params.get('focus_claim'),
      addressKind: 'brain_slug',
    };
  if (revision) throw new CatalogProtocolError('navigation.page');
  // Graph view is the omitted default; legacy `reader=graph` and `view=map` land there too.
  const reader = params.get('reader');
  return { kind: reader === 'index' ? 'index' : reader === 'recent' ? 'recent' : 'graph' };
}
export function destinationParams(destination: ReaderDestination): URLSearchParams {
  const params = new URLSearchParams();
  if (destination.kind === 'page') {
    const field =
      destination.addressKind === 'wiki_subject'
        ? 'wiki_subject'
        : destination.addressKind === 'claim_revision'
          ? 'claim'
          : destination.addressKind === 'brain_slug'
            ? 'brain_slug'
            : 'page';
    params.set(field, destination.pageKey);
    if (destination.revision) params.set('revision', JSON.stringify(destination.revision));
    if (destination.focusClaim) params.set('focus_claim', destination.focusClaim);
  } else if (destination.kind !== 'graph') params.set('reader', destination.kind);
  return params;
}
export function readerHref(destination: ReaderDestination): string {
  const query = destinationParams(destination).toString();
  return `${KNOWLEDGE_PATH}${query ? `?${query}` : ''}`;
}
export function safeReaderReturn(value: string | null): ReaderDestination {
  if (!value) return { kind: 'graph' };
  try {
    const url = new URL(value, 'https://reader.invalid');
    if (url.origin !== 'https://reader.invalid' || url.pathname !== KNOWLEDGE_PATH)
      return { kind: 'graph' };
    return destinationFromParams(url.searchParams);
  } catch {
    return { kind: 'graph' };
  }
}
export function resolvedSelector(
  selector: PageDestination,
  result: Extract<Resolution, { status: 'resolved' }>
): PageDestination {
  if (
    selector.revision &&
    result.requested_revision &&
    !equalRevision(selector.revision, result.requested_revision)
  )
    throw new CatalogProtocolError('resolve.revision');
  return {
    kind: 'page',
    pageKey: result.page_key,
    revision: selector.revision ?? historicalRevision(result.requested_revision),
    focusClaim: selector.focusClaim ?? result.focus_claim?.revision_id ?? null,
  };
}
export function revisionCompositionKey(reference: RevisionRef): string {
  if (reference.kind === 'accepted_set')
    return JSON.stringify([reference.kind, reference.page_key, reference.revision_set_hash]);
  return JSON.stringify(reference);
}
export function sameComposition(left: PageReadState, right: PageReadState): boolean {
  return (
    left.page_key === right.page_key &&
    left.library_fingerprint === right.library_fingerprint &&
    left.temporal_basis === right.temporal_basis &&
    revisionCompositionKey(left.displayed_revision) ===
      revisionCompositionKey(right.displayed_revision) &&
    revisionCompositionKey(left.current_revision) === revisionCompositionKey(right.current_revision)
  );
}
export function sameWindow(left: PageReadState, right: PageReadState): boolean {
  return (
    sameComposition(left, right) &&
    left.content_window_index === right.content_window_index &&
    left.body_hash === right.body_hash &&
    left.link_basis_hash === right.link_basis_hash &&
    left.scope_token === right.scope_token
  );
}
export function validateSelectedPage(selector: PageDestination, page: ReaderPage): void {
  if (
    page.entry.page_key !== selector.pageKey ||
    (selector.revision
      ? !equalRevision(selector.revision, page.displayed_revision)
      : page.mode !== 'current')
  )
    throw new CatalogProtocolError('reader.selection');
}
type Span = { start: number; end: number; complete: boolean };
function appendScalar(
  previous: { text: string; text_span: Span } | undefined,
  next: { text: string; text_span: Span }
) {
  const end = previous?.text_span.end ?? 0;
  if (
    next.text_span.start !== end ||
    [...next.text].length !== next.text_span.end - end ||
    (previous?.text_span.complete && (next.text || !next.text_span.complete))
  )
    throw new CatalogProtocolError('content.span');
  return { text: (previous?.text ?? '') + next.text, text_span: { ...next.text_span, start: 0 } };
}
function mergeFragments<T extends { text: string; text_span: Span }>(
  old: T[],
  incoming: T[],
  key: (row: T) => string
): T[] {
  const rows = [...old];
  for (const next of incoming) {
    const index = rows.findIndex(row => key(row) === key(next));
    const previous = index < 0 ? undefined : rows[index];
    const row = { ...next, ...appendScalar(previous, next) };
    if (index < 0) rows.push(row);
    else rows[index] = row;
  }
  return rows;
}
function mergeSlots(
  old: ReaderPage['properties'],
  incoming: ReaderPage['properties']
): ReaderPage['properties'] {
  const rows = [...old];
  for (const next of incoming) {
    const index = rows.findIndex(row => row.key === next.key);
    const previous = rows[index];
    if (next.text === null || next.text_span === null) {
      if (previous && JSON.stringify(previous) !== JSON.stringify(next))
        throw new CatalogProtocolError('content.property');
      if (index < 0) rows.push(next);
      continue;
    }
    const scalar = appendScalar(
      previous?.text !== null && previous?.text_span
        ? { text: previous.text, text_span: previous.text_span }
        : undefined,
      { text: next.text, text_span: next.text_span }
    );
    const value = { ...next, ...scalar };
    if (index < 0) rows.push(value);
    else rows[index] = value;
  }
  return rows;
}
function mergeContent(
  old: ReaderPage['content'] | null,
  next: ReaderPage['content']
): ReaderPage['content'] {
  if (old && old.kind !== next.kind) throw new CatalogProtocolError('content.authority');
  switch (next.kind) {
    case 'accepted_claims':
      return {
        ...next,
        statements: mergeFragments(
          old?.kind === next.kind ? old.statements : [],
          next.statements,
          row => row.revision.revision_id
        ),
      };
    case 'authored_article':
    case 'native_brain': {
      const previous = old?.kind === next.kind ? old : null;
      const scalar = appendScalar(
        previous && 'markdown' in previous
          ? { text: previous.markdown, text_span: previous.markdown_span }
          : undefined,
        { text: next.markdown, text_span: next.markdown_span }
      );
      if (next.kind === 'authored_article')
        return { ...next, markdown: scalar.text, markdown_span: scalar.text_span };
      const native = old?.kind === 'native_brain' ? old : null;
      return {
        ...next,
        markdown: scalar.text,
        markdown_span: scalar.text_span,
        claims: mergeFragments(native?.claims ?? [], next.claims, row => row.id),
        revision_reason: next.revision_reason
          ? appendScalar(native?.revision_reason ?? undefined, next.revision_reason)
          : (native?.revision_reason ?? null),
      };
    }
    case 'governed_document':
      return {
        ...next,
        slots: mergeSlots(old?.kind === next.kind ? old.slots : [], next.slots),
        components: mergeFragments(
          old?.kind === next.kind ? old.components : [],
          next.components,
          row => `${row.field}:${row.key}`
        ),
      };
    case 'derived_view':
      return {
        ...next,
        members: [...(old?.kind === next.kind ? old.members : []), ...next.members].filter(
          (row, i, rows) => rows.findIndex(item => item.page_key === row.page_key) === i
        ),
      };
  }
}
export function appendWindow(previous: ReaderDocument | null, next: ReaderPage): ReaderDocument {
  const index = next.content_window.index;
  if (previous && !sameComposition(previous.windows[0].state, next.read_state))
    throw new CatalogProtocolError('reader.composition');
  if (index < (previous?.windows.length ?? 0)) {
    if (previous && sameWindow(previous.windows[index].state, next.read_state)) return previous;
    throw new CatalogProtocolError('reader.duplicate');
  }
  if (index !== (previous?.windows.length ?? 0)) throw new CatalogProtocolError('reader.window');
  return {
    page: {
      ...next,
      content: mergeContent(previous?.page.content ?? null, next.content),
      properties: mergeSlots(previous?.page.properties ?? [], next.properties),
    },
    windows: [
      ...(previous?.windows ?? []),
      {
        state: next.read_state,
        links: next.links,
        contentSummary: visibleDocumentSummary(next),
      },
    ],
    outgoing: previous?.outgoing ?? null,
  };
}

export function uniqueLinks(links: Link[]): Link[] {
  const seen = new Set<string>();
  return links.filter(link => {
    const key = JSON.stringify(link);
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
export function appendOutgoing(
  document: ReaderDocument,
  result: LinkPage,
  more: boolean
): ReaderDocument {
  return {
    ...document,
    outgoing: {
      latest: result,
      pages: [...(more ? (document.outgoing?.pages ?? []) : []), result],
    },
  };
}
export function documentLinkPages(document: ReaderDocument | null): LinkPage[] {
  return (
    document?.windows.map(window => {
      const selected =
        document.outgoing?.pages.filter(page => {
          const sources =
            page.read_state.kind === 'batch_links' ? page.read_state.sources : [page.read_state];
          return sources.some(source => sameWindow(window.state, { ...window.state, ...source }));
        }) ?? [];
      const links = uniqueLinks([
        ...window.links.links,
        ...selected.flatMap(page =>
          page.links.filter(
            link =>
              link.source_page_key === window.state.page_key &&
              revisionCompositionKey(link.source_revision) ===
                revisionCompositionKey(window.state.displayed_revision) &&
              link.source_content_window_index === window.state.content_window_index
          )
        ),
      ]);
      const complete = selected.at(-1)?.pagination.complete;
      return {
        ...window.links,
        links,
        visible_count: links.length,
        pagination: complete
          ? { ...window.links.pagination, complete: true, next_cursor: null }
          : window.links.pagination,
        truncated: complete ? false : window.links.truncated,
      };
    }) ?? []
  );
}

/** The graph preview shows at most this many code points of a page's first window. */
export const PREVIEW_CODE_POINTS = 180;

function visibleDocumentSummary(page: ReaderPage): string {
  if (page.content.kind !== 'derived_view') return previewExcerpt(page) ?? '';
  const points = [
    ...page.content.members
      .map(member => member.title)
      .join('; ')
      .trim(),
  ];
  if (!points.length) return '';
  const summary = points.slice(0, PREVIEW_CODE_POINTS).join('');
  return points.length > PREVIEW_CODE_POINTS || !page.content_window.complete
    ? `${summary}…`
    : summary;
}

function formatUnclosedWikiLinkBody(body: string): string {
  const pipe = body.indexOf('|');
  return pipe >= 0
    ? body.slice(pipe + 1).trim() || body.slice(0, pipe).trim()
    : body.trim();
}

function stripEndUnclosedWikiLink(text: string): string {
  return text.replace(/([ \t]*)\[\[([^[\]]*?)\]?$/, (_match, leadSpace: string, body: string) => {
    const display = formatUnclosedWikiLinkBody(body);
    return display ? `${leadSpace}${display}` : '';
  });
}

function normalizePreviewText(raw: string, incomplete: boolean): string {
  let text = raw
    .replace(
      /\[\[([^[\]|]+)(?:\|([^[\]]*))?\]\]/g,
      (_match, key: string, label?: string) => label?.trim() || key.trim()
    )
    .replace(/[ \t]*\*\*[ \t]*(…|\.\.\.)(\s*)$/gm, '$1$2')
    .replace(/\*\*/g, '')
    .replace(
      /([ \t]*)\[\[([^[\]]*?)\]?(…|\.\.\.)(\s*)$/gm,
      (_match, leadSpace: string, body: string, ellipsis: string, trail: string) => {
        const display = formatUnclosedWikiLinkBody(body);
        return display ? `${leadSpace}${display}${ellipsis}${trail}` : `${ellipsis}${trail}`;
      }
    );
  if (incomplete) {
    text = stripEndUnclosedWikiLink(text);
  }
  return text;
}

/**
 * Plain preview text from the first readable window of a page, or null when that window
 * holds no previewable text. Wikilinks keep their label and `**` is dropped, including
 * clipped trailing `[[` / `**` delimiters in truncated summaries or partial windows. The cut
 * counts code points, so a surrogate pair is never split, and an ellipsis marks either
 * a cut or a window that is not the whole field.
 */
export function previewExcerpt(page: ReaderPage): string | null {
  const content = page.content;
  let source: { text: string; complete: boolean } | null = null;
  if (content.kind === 'authored_article' || content.kind === 'native_brain')
    source = {
      text: content.markdown,
      complete: content.markdown_span.complete,
    };
  else if (content.kind === 'accepted_claims' && content.statements[0])
    source = {
      text: content.statements[0].text,
      complete: content.statements[0].text_span.complete,
    };
  else if (content.kind === 'governed_document') {
    const slot = content.slots.find(row => row.text !== null);
    if (slot && slot.text !== null && slot.text_span)
      source = { text: slot.text, complete: slot.text_span.complete };
  }
  if (!source) return null;
  const incomplete = !source.complete || !page.content_window.complete;
  const normalized = normalizePreviewText(source.text, incomplete).trim();
  const points = [...normalized];
  if (!points.length) return null;
  const cut = points.length > PREVIEW_CODE_POINTS;
  let shown = points.slice(0, PREVIEW_CODE_POINTS).join('');
  if (cut) {
    shown = stripEndUnclosedWikiLink(shown);
    if (!shown.trim()) return null;
  }
  const needsEllipsis = cut || incomplete;
  return needsEllipsis && !shown.endsWith('…') ? `${shown}…` : shown;
}
