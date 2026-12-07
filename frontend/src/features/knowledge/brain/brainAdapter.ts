import { z } from 'zod';

import {
  parseBusinessMetadata,
  row,
  text,
  whole,
  positiveWhole,
  list,
  uuid,
  nullableUuid,
  dateTime,
  oneOf,
  unique,
  parseClaimSnapshot,
  exactClaim,
  assertSelectionMatches,
  parseBrainProposalPreview,
  type Row,
} from './brainPreviewParser';
export { parseBrainProposalPreview } from './brainPreviewParser';
import { BRAIN_PAGE_TYPE_SET } from './brainContracts';
import { ApiClientError, requestJson } from '@/data/apiClient';

import type {
  CuratedPageInput,
  BrainAcceptDecision,
  BrainAcceptedProposal,
  BrainAcceptedPage,
  BrainAcceptResult,
  BrainAlwaysOnToggleResult,
  BrainApplyTendingLinksResult,
  BrainClaimSnapshot,
  BrainCorePackStatus,
  BrainDismissDecision,
  BrainDismissResult,
  BrainCounts,
  BrainDreamingBrain,
  BrainDreamingChange,
  BrainDreamingReport,
  BrainEpistemicStatus,
  BrainKnowledgeCategory,
  BrainKnowledgePrepared,
  BrainKnowledgeProposal,
  BrainKnowledgePurpose,
  BrainKnowledgeResult,
  BrainOwner,
  BrainPageSummary,
  BrainProposalPreview,
  BrainProposalSelection,
  BrainQueue,
  BrainQueueQuery,
  BrainRelatedFact,
  BrainReplacesNote,
  BrainRestoreResult,
  BrainRetirement,
  BrainRevision,
  BrainReviewedSnapshot,
  BrainVerifyPageResult,
  KnowledgeSourceMode,
} from './brainContracts';

/**
 * Typed fetchers for the Company Brain review routes. Route spellings are verbatim
 * from `backend/organization_knowledge/brain_urls.py`. Envelopes are parsed, not
 * cast: a field the server stops sending fails loud instead of rendering blank.
 */

const BASE = '/organization-knowledge/brain';

/**
 * The queue envelope's counting keys. They are required: a payload without them is a
 * protocol error, never “nothing is waiting”, so no key may fall back to zero.
 */
const QUEUE_COUNTS = z.object({
  total: z.number().int().nonnegative(),
  truncated: z.boolean(),
  facets: z.object({
    company: z.number().int().nonnegative(),
    market: z.number().int().nonnegative(),
    story: z.number().int().nonnegative(),
    motion: z.number().int().nonnegative(),
    memory: z.number().int().nonnegative(),
    support: z.number().int().nonnegative(),
    other: z.number().int().nonnegative(),
  }),
});

function queueCounts(body: Row): Pick<BrainQueue, 'total' | 'truncated' | 'facets'> {
  const parsed = QUEUE_COUNTS.safeParse(body);
  if (!parsed.success) {
    const issue = parsed.error.issues[0];
    const where = issue.path.length ? `queue.${issue.path.map(String).join('.')}` : 'queue';
    throw new Error(`Brain response: ${where} ${issue.message}`);
  }
  return parsed.data;
}

function optionalText(source: Row, key: string): string {
  const value = source[key];
  return typeof value === 'string' ? value : '';
}

/**
 * A key an older server omits, which is not the same as a key it sends wrong: absent is a
 * missing summary, anything but text is a broken envelope and must fail loud.
 */
function optionalStrictText(source: Row, key: string, where: string): string | undefined {
  const value = source[key];
  if (value === undefined) return undefined;
  if (typeof value !== 'string') throw new Error(`Brain response: ${where}.${key} is not text`);
  return value;
}

function parseReplacesNote(value: unknown): BrainReplacesNote | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const note = value as Row;
  return {
    claim_id: optionalText(note, 'claim_id'),
    text: optionalText(note, 'text'),
    page_title: optionalText(note, 'page_title'),
    observed_at: optionalText(note, 'observed_at'),
  };
}

export function parseBrainQueue(payload: unknown): BrainQueue {
  const body = row(payload, 'queue');
  const counts = queueCounts(body);
  return {
    ...counts,
    pages: list(body, 'pages', 'queue').map((raw, i) => {
      const where = `pages[${i}]`;
      const page = row(raw, where);
      const summary = optionalStrictText(page, 'summary', where);
      return {
        page_id: text(page, 'page_id', where),
        slug: text(page, 'slug', where),
        title: text(page, 'title', where),
        ...(summary === undefined ? {} : { summary }),
        ...(page.business_metadata === undefined
          ? {}
          : { business_metadata: parseBusinessMetadata(page.business_metadata) }),
        page_type: text(page, 'page_type', where),
        author_kind: text(page, 'author_kind', where),
        author_ref: text(page, 'author_ref', where),
        author_name: optionalText(page, 'author_name'),
        claims: list(page, 'claims', where).map((c, j) => {
          const claim = row(c, `${where}.claims[${j}]`);
          return {
            claim_id: text(claim, 'claim_id', where),
            text: text(claim, 'text', where),
            source_ref: text(claim, 'source_ref', where),
            replaces: parseReplacesNote(claim.replaces),
          };
        }),
      };
    }),
    claims: list(body, 'claims', 'queue').map((raw, i) => {
      const where = `claims[${i}]`;
      const claim = row(raw, where);
      return {
        claim_id: text(claim, 'claim_id', where),
        page_slug: text(claim, 'page_slug', where),
        text: text(claim, 'text', where),
        source_ref: text(claim, 'source_ref', where),
        replaces: parseReplacesNote(claim.replaces),
      };
    }),
    edits: list(body, 'edits', 'queue').map((raw, i) => {
      const where = `edits[${i}]`;
      const edit = row(raw, where);
      return {
        edit_id: text(edit, 'edit_id', where),
        page_id: text(edit, 'page_id', where),
        page_slug: text(edit, 'page_slug', where),
        title: text(edit, 'title', where),
        reason: text(edit, 'reason', where),
        proposed_by: text(edit, 'proposed_by', where),
        proposed_by_name: optionalText(edit, 'proposed_by_name'),
        base_version: whole(edit, 'base_version', where),
      };
    }),
  };
}

const EPISTEMIC_STATUS_SET = new Set<BrainEpistemicStatus>([
  'verified',
  'supported',
  'learning',
  'contested',
  'debunked',
]);

const KNOWLEDGE_PURPOSE_SET = new Set<BrainKnowledgePurpose>([
  'resource_routing',
  'copy_and_voice_rule',
  'domain_interpretation',
  'operational_metric',
]);

export function parseBrainPages(payload: unknown): BrainPageSummary[] {
  return list(row(payload, 'pages'), 'pages', 'response').map((raw, i) => {
    const where = `pages[${i}]`;
    const page = row(raw, where);
    const ep = page.epistemic_status;
    const purp = page.purpose;
    const sparkline = Array.isArray(page.daily_sparkline_30d)
      ? page.daily_sparkline_30d.filter((n): n is number => typeof n === 'number')
      : undefined;
    return {
      id: text(page, 'id', where),
      slug: text(page, 'slug', where),
      title: text(page, 'title', where),
      ...(page.business_metadata === undefined
        ? {}
        : { business_metadata: parseBusinessMetadata(page.business_metadata) }),
      page_type: text(page, 'page_type', where),
      body: text(page, 'body', where),
      as_of: text(page, 'as_of', where),
      ...(typeof ep === 'string' && EPISTEMIC_STATUS_SET.has(ep as BrainEpistemicStatus)
        ? { epistemic_status: ep as BrainEpistemicStatus }
        : {}),
      ...(typeof page.agent_rule === 'string' ? { agent_rule: page.agent_rule } : {}),
      ...(typeof purp === 'string' && KNOWLEDGE_PURPOSE_SET.has(purp as BrainKnowledgePurpose)
        ? { purpose: purp as BrainKnowledgePurpose }
        : {}),
      ...(typeof page.canonical_question === 'string'
        ? { canonical_question: page.canonical_question }
        : {}),
      ...(typeof page.state_key === 'string' ? { state_key: page.state_key } : {}),
      ...(typeof page.importance_weight === 'number'
        ? { importance_weight: page.importance_weight }
        : {}),
      ...(typeof page.retrieval_count_30d === 'number'
        ? { retrieval_count_30d: page.retrieval_count_30d }
        : {}),
      ...(sparkline ? { daily_sparkline_30d: sparkline } : {}),
    };
  });
}

function frozenClaims(source: Row, where: string): BrainClaimSnapshot[] {
  const claims = list(source, 'claims', where).map((raw, index) => {
    const claim = row(raw, `${where}.claims[${index}]`);
    return parseClaimSnapshot({ ...claim, claim_id: claim.id }, `${where}.claims[${index}]`);
  });
  unique(
    claims.map(claim => claim.claim_id),
    `${where}.claims`
  );
  return claims;
}

function acceptedProposals(source: Row, where: string): BrainAcceptedProposal[] {
  const proposals = list(source, 'accepted_proposals', where).map(raw => {
    const proposal = row(raw, `${where}.accepted_proposals`);
    return {
      kind: oneOf(
        proposal,
        'kind',
        where,
        new Set<BrainAcceptedProposal['kind']>(['page', 'claim', 'edit'])
      ),
      proposal_id: uuid(proposal, 'proposal_id', where),
    };
  });
  unique(
    proposals.map(proposal => `${proposal.kind}:${proposal.proposal_id}`),
    `${where}.accepted_proposals`
  );
  return proposals;
}

export function parseBrainHistory(payload: unknown): BrainRevision[] {
  return list(row(payload, 'history'), 'revisions', 'history').map((raw, i) => {
    const where = `revisions[${i}]`;
    const revision = row(raw, where);
    return {
      revision_id: uuid(revision, 'revision_id', where),
      ...(revision.business_metadata === undefined
        ? {}
        : { business_metadata: parseBusinessMetadata(revision.business_metadata) }),
      page_type: oneOf(revision, 'page_type', where, BRAIN_PAGE_TYPE_SET),
      as_of: dateTime(revision, 'as_of', where),
      claims: frozenClaims(revision, where),
      accepted_proposals: acceptedProposals(revision, where),
      reason: text(revision, 'reason', where),
      version: whole(revision, 'version', where),
      title: text(revision, 'title', where),
      body: text(revision, 'body', where),
      accepted_by: text(revision, 'accepted_by', where),
      accepted_at: text(revision, 'accepted_at', where),
    };
  });
}

/** The queue's query string; empty means the bare route, never a trailing "?". */
export function brainQueueSearch(query: BrainQueueQuery): string {
  const params = new URLSearchParams();
  const q = (query.q ?? '').trim();
  if (q) params.set('q', q);
  if (query.group) params.set('group', query.group);
  const pageType = (query.page_type ?? '').trim();
  if (pageType) params.set('page_type', pageType);
  return params.toString();
}

export async function fetchBrainQueue(query: BrainQueueQuery = {}): Promise<BrainQueue> {
  const search = brainQueueSearch(query);
  return parseBrainQueue(
    await requestJson<unknown>(`${BASE}/review-queue/${search ? `?${search}` : ''}`)
  );
}

function previewSearch(selection: BrainProposalSelection): string {
  const params = new URLSearchParams();
  if (selection.kind === 'claim') {
    params.set('page_slug', selection.page_slug);
    params.set('claim_id', selection.claim_id);
  } else {
    params.set('page_id', selection.page_id);
    if (selection.kind === 'page') params.set('with_claims', String(selection.with_claims));
    if (selection.kind === 'edit') params.set('edit_id', selection.edit_id);
  }
  return params.toString();
}

export async function fetchBrainProposalPreview(
  selection: BrainProposalSelection,
  signal?: AbortSignal
): Promise<BrainProposalPreview> {
  const payload = await requestJson<unknown>(
    `${BASE}/review-queue/preview/?${previewSearch(selection)}`,
    {
      signal,
    }
  );
  return parseBrainProposalPreview(payload, selection);
}

function acceptDecision(
  selection: BrainProposalSelection,
  preview: BrainProposalPreview
): BrainAcceptDecision {
  const common = {
    decision: 'accept' as const,
    page_id: preview.target.page_id,
    preview_token: preview.preview_token,
    base_version: preview.base.version,
  };
  if (selection.kind === 'page') return { ...common, with_claims: selection.with_claims };
  if (selection.kind === 'claim') return { ...common, claim_id: selection.claim_id };
  return { ...common, edit_id: selection.edit_id };
}

export async function acceptBrainProposal(
  selection: BrainProposalSelection,
  preview: BrainProposalPreview
): Promise<BrainAcceptResult> {
  assertSelectionMatches(selection, preview);
  const decision = acceptDecision(selection, preview);
  const result = row(
    await requestJson<unknown>(`${BASE}/review-queue/decision/`, {
      method: 'POST',
      body: JSON.stringify(decision),
    }),
    'decision'
  );
  const outcome = text(result, 'decision', 'decision');
  if (outcome !== 'accept') {
    throw new Error('Brain response: decision.decision is not accept');
  }
  const pageId = uuid(result, 'page_id', 'decision');
  if (pageId !== preview.target.page_id) {
    throw new Error('Brain response: accepted page does not match the reviewed page');
  }
  const acceptedClaims = unique(
    list(result, 'accepted_claims', 'decision').map((raw, index) =>
      uuid({ value: raw }, 'value', `decision.accepted_claims[${index}]`)
    ),
    'decision.accepted_claims'
  );
  const expectedClaims = preview.diff.claims_added;
  if (
    acceptedClaims.length !== expectedClaims.length ||
    acceptedClaims.some(id => !expectedClaims.includes(id))
  ) {
    throw new Error('Brain response: accepted claims do not match the reviewed proposal');
  }
  const responseEditId =
    result.edit_id === undefined ? undefined : uuid(result, 'edit_id', 'decision');
  if (
    selection.kind === 'edit' ? responseEditId !== selection.edit_id : responseEditId !== undefined
  ) {
    throw new Error('Brain response: accepted edit does not match the reviewed edit');
  }
  const version = positiveWhole(result, 'revision_version', 'decision');
  if (version !== preview.base.version + 1) {
    throw new Error('Brain response: acceptance revision does not follow the reviewed base');
  }
  return {
    decision: 'accept',
    page_id: pageId,
    revision_version: version,
    accepted_claims: acceptedClaims,
    ...(responseEditId ? { edit_id: responseEditId } : {}),
  };
}

function dismissDecision(selection: BrainProposalSelection, reason: string): BrainDismissDecision {
  if (selection.kind === 'page') return { decision: 'dismiss', reason, page_id: selection.page_id };
  if (selection.kind === 'claim') {
    return {
      decision: 'dismiss',
      reason,
      page_slug: selection.page_slug,
      claim_id: selection.claim_id,
    };
  }
  return {
    decision: 'dismiss',
    reason,
    page_id: selection.page_id,
    edit_id: selection.edit_id,
  };
}

export async function dismissBrainProposal(
  selection: BrainProposalSelection,
  reason: string
): Promise<BrainDismissResult> {
  const result = row(
    await requestJson<unknown>(`${BASE}/review-queue/decision/`, {
      method: 'POST',
      body: JSON.stringify(dismissDecision(selection, reason)),
    }),
    'decision'
  );
  if (text(result, 'decision', 'decision') !== 'dismiss') {
    throw new Error('Brain response: decision.decision is not dismiss');
  }
  const pageId = uuid(result, 'page_id', 'decision');
  const claimId = nullableUuid(result, 'claim_id', 'decision');
  const editId = result.edit_id === undefined ? undefined : uuid(result, 'edit_id', 'decision');
  if (selection.kind === 'claim' && claimId !== selection.claim_id) {
    throw new Error('Brain response: dismissed claim does not match the selected claim');
  }
  if (selection.kind !== 'claim' && claimId !== null) {
    throw new Error('Brain response: dismissal unexpectedly names a claim');
  }
  if (selection.kind === 'edit' ? editId !== selection.edit_id : editId !== undefined) {
    throw new Error('Brain response: dismissed edit does not match the selected edit');
  }
  return {
    decision: 'dismiss',
    page_id: pageId,
    claim_id: claimId,
    ...(editId ? { edit_id: editId } : {}),
  };
}

export function parseBrainAcceptedPage(payload: unknown): BrainAcceptedPage {
  const page = row(payload, 'page');
  const claims = list(page, 'claims', 'page').map((raw, index) => {
    const claim = row(raw, `page.claims[${index}]`);
    const revisionId = nullableUuid(claim, 'revision_id', 'page.claim');
    const revisionVersion =
      claim.revision_version === null
        ? null
        : positiveWhole(claim, 'revision_version', 'page.claim');
    if ((revisionId === null) !== (revisionVersion === null))
      throw new Error('Brain response: incomplete claim provenance');
    return {
      ...parseClaimSnapshot({ ...claim, claim_id: claim.id }, `page.claims[${index}]`),
      revision_id: revisionId,
      revision_version: revisionVersion,
    };
  });
  unique(
    claims.map(claim => claim.claim_id),
    'page.claims'
  );
  return {
    id: uuid(page, 'id', 'page'),
    slug: text(page, 'slug', 'page'),
    title: text(page, 'title', 'page'),
    ...(page.business_metadata === undefined
      ? {}
      : { business_metadata: parseBusinessMetadata(page.business_metadata) }),
    page_type: oneOf(page, 'page_type', 'page', BRAIN_PAGE_TYPE_SET),
    body: text(page, 'body', 'page'),
    as_of: dateTime(page, 'as_of', 'page'),
    ...(page.category === undefined ? {} : { category: oneOf(page, 'category', 'page', KNOWLEDGE_CATEGORIES) }),
    claims,
  };
}

export async function fetchBrainAcceptedPage(slug: string): Promise<BrainAcceptedPage> {
  return parseBrainAcceptedPage(
    await requestJson<unknown>(`${BASE}/pages/${encodeURIComponent(slug)}/`)
  );
}

export function acceptedPageMatchesPreview(
  page: BrainAcceptedPage,
  preview: BrainReviewedSnapshot
): boolean {
  const proposed = preview.proposed;
  return (
    page.id === preview.target.page_id &&
    page.slug === preview.target.page_slug &&
    page.page_type === proposed.page_type &&
    page.title === proposed.title &&
    page.body === proposed.body &&
    JSON.stringify(parseBusinessMetadata(page.business_metadata)) ===
      JSON.stringify(parseBusinessMetadata(proposed.business_metadata)) &&
    page.as_of === proposed.as_of &&
    page.claims.length === proposed.claims.length &&
    page.claims.every((claim, index) => exactClaim(claim, proposed.claims[index]))
  );
}

export async function fetchBrainHistory(slug: string): Promise<BrainRevision[]> {
  return parseBrainHistory(
    await requestJson<unknown>(`${BASE}/pages/${encodeURIComponent(slug)}/history/`)
  );
}

/** The receipt's page + version is unique and immutable; latest is not the accepted revision. */
export async function readBackBrainAcceptance(
  reviewed: BrainReviewedSnapshot,
  version: number
): Promise<BrainRevision> {
  if (version !== reviewed.base.version + 1) throw new Error('Unexpected acceptance version');
  const [page, history] = await Promise.all([
    fetchBrainAcceptedPage(reviewed.target.page_slug),
    fetchBrainHistory(reviewed.target.page_slug),
  ]);
  if (page.id !== reviewed.target.page_id || page.slug !== reviewed.target.page_slug)
    throw new Error('Accepted page identity mismatch');
  const matches = history.filter(revision => revision.version === version);
  const revision = matches[0];
  if (
    matches.length !== 1 ||
    !revision ||
    !acceptedPageMatchesPreview(
      {
        ...revision,
        id: page.id,
        slug: page.slug,
        claims: revision.claims.map(claim => ({
          ...claim,
          revision_id: null,
          revision_version: null,
        })),
      },
      reviewed
    )
  )
    throw new Error('Immutable accepted revision does not match reviewed snapshot');
  if (
    reviewed.base.kind === 'revision' &&
    !history.some(
      base =>
        base.version === reviewed.base.version && base.revision_id === reviewed.base.revision_id
    )
  )
    throw new Error('Reviewed base revision is absent');
  return revision;
}

/** GET-only recovery requires committed correlation, never merely matching content. */
export async function reconcileBrainAcceptance(
  reviewed: BrainReviewedSnapshot
): Promise<BrainRevision | null> {
  const revision = await readBackBrainAcceptance(reviewed, reviewed.base.version + 1);
  return revision.accepted_proposals.some(
    proposal =>
      proposal.kind === reviewed.target.kind && proposal.proposal_id === reviewed.target.proposal_id
  )
    ? revision
    : null;
}

export async function restoreBrainRevision(
  slug: string,
  version: number,
  reason: string
): Promise<BrainRestoreResult> {
  const result = row(
    await requestJson<unknown>(`${BASE}/pages/${encodeURIComponent(slug)}/restore/`, {
      method: 'POST',
      body: JSON.stringify({ version, reason }),
    }),
    'restore'
  );
  return {
    page_id: text(result, 'page_id', 'restore'),
    revision_version: whole(result, 'revision_version', 'restore'),
  };
}

export type BrainPageRoleResult = {
  slug: string;
  page_id: string;
  roles: string[];
  changed: boolean;
};

/** Administrator decision: one accepted role for an organization or person page. */
export async function setBrainPageRole(slug: string, role: string): Promise<BrainPageRoleResult> {
  const result = row(
    await requestJson<unknown>(`${BASE}/pages/${encodeURIComponent(slug)}/role/`, {
      method: 'POST',
      body: JSON.stringify({ role }),
    }),
    'role'
  );
  if (typeof result.changed !== 'boolean')
    throw new Error('Brain response: role.changed is not boolean');
  return {
    slug: text(result, 'slug', 'role'),
    page_id: text(result, 'page_id', 'role'),
    roles: list(result, 'roles', 'role').map((raw, i) => {
      if (typeof raw !== 'string') throw new Error(`Brain response: role.roles[${i}] is not text`);
      return raw;
    }),
    changed: result.changed,
  };
}

export type BrainFailureKind = 'denied' | 'not_found' | 'conflict' | 'failed' | 'outcome_unknown';

export type BrainFailure = { kind: BrainFailureKind; message: string };

/** Plain-language outcome for a failed Brain call; never a raw server key or stack. */
export function brainFailure(error: unknown): BrainFailure {
  const status = error instanceof ApiClientError ? error.status : null;
  if (status === 401 || status === 403) {
    return {
      kind: 'denied',
      message: 'You do not have access to this Company Brain action.',
    };
  }
  if (status === 404) {
    return {
      kind: 'not_found',
      message: 'This item is no longer here. It may have been decided or removed. Reload the list.',
    };
  }
  if (status === 409) {
    return {
      kind: 'conflict',
      message:
        'Someone already decided this, or it changed. Reload the list to see where it stands.',
    };
  }
  return {
    kind: 'failed',
    message: 'This could not be completed. Try again.',
  };
}

/** Preview failures discard content and never reveal raw server detail. */
export function brainPreviewFailure(error: unknown): BrainFailure {
  const status = error instanceof ApiClientError ? error.status : null;
  if (status === 401 || status === 403 || status === 404) {
    return {
      kind: status === 404 ? 'not_found' : 'denied',
      message: 'This proposal is not available to review.',
    };
  }
  if (status === 409) {
    return {
      kind: 'conflict',
      message: 'This proposal changed or was already decided. Review it again before accepting.',
    };
  }
  return {
    kind: 'failed',
    message: 'The full proposal could not be loaded. Reload to try again.',
  };
}

/** A lost/invalid POST response is an unknown outcome, never evidence that no write occurred. */
export function brainDecisionFailure(error: unknown): BrainFailure {
  const status = error instanceof ApiClientError ? error.status : null;
  if (status === 401 || status === 403) {
    return {
      kind: 'denied',
      message: 'This proposal is not available to review.',
    };
  }
  if (status === 404) {
    return {
      kind: 'not_found',
      message: 'This proposal is no longer available.',
    };
  }
  if (status === 409) {
    return {
      kind: 'conflict',
      message: 'This proposal changed or was already decided. Review it again before accepting.',
    };
  }
  if (status === 400) {
    return {
      kind: 'failed',
      message:
        'The reviewed proposal could not be accepted. Reload the proposal before trying again.',
    };
  }
  return {
    kind: 'outcome_unknown',
    message: 'We could not confirm the result. Check acceptance before taking another action.',
  };
}

export async function proposeCuratedPage(input: CuratedPageInput) {
  const result = row(
    await requestJson<unknown>(`${BASE}/pages/`, {
      method: 'POST',
      body: JSON.stringify(input),
    }),
    'proposal'
  );
  if (result.status !== 'proposed') throw new Error('Brain response: proposal status is invalid');
  return { page_id: uuid(result, 'page_id', 'proposal'), slug: text(result, 'slug', 'proposal') };
}

function textList(source: Row, key: string, where: string): string[] {
  return list(source, key, where).map((value, index) => {
    if (typeof value !== 'string')
      throw new Error(`Brain response: ${where}.${key}[${index}] is not text`);
    return value;
  });
}

export function parseBrainDreamingReport(payload: unknown): BrainDreamingReport {
  const body = row(payload, 'dreaming');
  const night = body.night === null ? null : text(body, 'night', 'dreaming');
  const status = text(body, 'status', 'dreaming');
  const observations = list(body, 'observations', 'dreaming').map((raw, i) => {
    const where = `dreaming.observations[${i}]`;
    const observation = row(raw, where);
    return {
      observation_id: text(observation, 'observation_id', where),
      observation_type: text(observation, 'observation_type', where),
      surface: text(observation, 'surface', where),
      status: text(observation, 'status', where),
      statement: text(observation, 'statement', where),
      action: text(observation, 'action', where),
      claims_added: whole(observation, 'claims_added', where),
      source_read_ids: textList(observation, 'source_read_ids', where),
      suppression_reasons: textList(observation, 'suppression_reasons', where),
      slug: observation.slug === null ? null : text(observation, 'slug', where),
    };
  });
  const proposals = list(body, 'proposals', 'dreaming').map((raw, i) => {
    const where = `dreaming.proposals[${i}]`;
    const proposal = row(raw, where);
    return {
      slug: text(proposal, 'slug', where),
      title: text(proposal, 'title', where),
      status: text(proposal, 'status', where),
      claims: list(proposal, 'claims', where).map((claim, j) => {
        const at = `${where}.claims[${j}]`;
        const rowClaim = row(claim, at);
        return {
          text: text(rowClaim, 'text', at),
          source_ref: text(rowClaim, 'source_ref', at),
          observed_at: text(rowClaim, 'observed_at', at),
          status: text(rowClaim, 'status', at),
        };
      }),
    };
  });
  const changes: BrainDreamingChange[] = (
    body.changes === undefined ? [] : list(body, 'changes', 'dreaming')
  ).map((raw, i) => {
    const where = `dreaming.changes[${i}]`;
    const change = row(raw, where);
    return {
      kind: text(change, 'kind', where),
      why: text(change, 'why', where),
      note: text(change, 'note', where),
      action: text(change, 'action', where),
      decision: text(change, 'decision', where),
      pages: list(change, 'pages', where).map((rawPage, j) => {
        const at = `${where}.pages[${j}]`;
        const page = row(rawPage, at);
        return {
          slug: text(page, 'slug', at),
          title: text(page, 'title', at),
          page_id: page.page_id === null ? null : text(page, 'page_id', at),
        };
      }),
    };
  });
  return {
    night,
    status,
    observations,
    proposals,
    changes,
    brain: parseBrainTotals(body.brain),
    checked_nights: textList(body, 'checked_nights', 'dreaming'),
  };
}

function counts(source: unknown, where: string): BrainCounts {
  const value = row(source, where);
  return {
    pages: whole(value, 'pages', where),
    links: whole(value, 'links', where),
    orphan_pages: whole(value, 'orphan_pages', where),
  };
}

function parseBrainTotals(raw: unknown): BrainDreamingBrain | null {
  if (raw === undefined || raw === null) return null;
  const brain = row(raw, 'dreaming.brain');
  const found = row(brain.found, 'dreaming.brain.found');
  const phrasing = row(brain.phrasing, 'dreaming.brain.phrasing');
  return {
    before: counts(brain.before, 'dreaming.brain.before'),
    after: counts(brain.after, 'dreaming.brain.after'),
    links_written: whole(brain, 'links_written', 'dreaming.brain'),
    found: {
      unlinked_pages: whole(found, 'unlinked_pages', 'dreaming.brain.found'),
      conflicts: whole(found, 'conflicts', 'dreaming.brain.found'),
      stale: whole(found, 'stale', 'dreaming.brain.found'),
    },
    model_turns: whole(brain, 'model_turns', 'dreaming.brain'),
    phrasing: {
      status: text(phrasing, 'status', 'dreaming.brain.phrasing'),
      ...(typeof phrasing.reason === 'string' ? { reason: phrasing.reason } : {}),
      ...(typeof phrasing.pages_asked === 'number' ? { pages_asked: phrasing.pages_asked } : {}),
    },
  };
}

export async function fetchBrainDreamingReport(): Promise<BrainDreamingReport> {
  return parseBrainDreamingReport(await requestJson<unknown>(`${BASE}/dreaming/`));
}

const KNOWLEDGE_CATEGORIES = new Set<BrainKnowledgeCategory>([
  'company',
  'products',
  'customers-and-icp',
  'messaging-and-voice',
  'objections-and-competitors',
  'playbooks',
  'client-or-workspace',
]);

function parseOwner(value: unknown): BrainOwner | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  const owner = value as Row;
  return { ref: optionalText(owner, 'ref'), name: optionalText(owner, 'name') };
}

function parsePlacement(value: unknown, where: string) {
  const placement = row(value, where);
  return {
    category: oneOf(placement, 'category', where, KNOWLEDGE_CATEGORIES),
    folder: text(placement, 'folder', where),
    page_type: oneOf(placement, 'page_type', where, BRAIN_PAGE_TYPE_SET),
  };
}

export function parseBrainKnowledgeProposal(payload: unknown): BrainKnowledgeProposal {
  const body = row(payload, 'knowledge proposal');
  const replaces = body.replaces;
  return {
    page_id: uuid(body, 'page_id', 'knowledge proposal'),
    slug: text(body, 'slug', 'knowledge proposal'),
    status: oneOf(body, 'status', 'knowledge proposal', new Set(['proposed'])),
    placement: parsePlacement(body.placement, 'knowledge proposal.placement'),
    owner: parseOwner(body.owner),
    replaces:
      replaces && typeof replaces === 'object' && !Array.isArray(replaces)
        ? {
            replaces_claim_id: optionalText(replaces as Row, 'replaces_claim_id'),
            replaces_text: optionalText(replaces as Row, 'replaces_text'),
          }
        : null,
  };
}

export function parseBrainKnowledgeResult(payload: unknown): BrainKnowledgeResult {
  const body = row(payload, 'knowledge result');
  if (body.scope === 'personal') {
    return { scope: 'personal', title: optionalText(body, 'title'), owner: parseOwner(body.owner) };
  }
  return { scope: 'shared', ...parseBrainKnowledgeProposal(payload) };
}

export type BrainKnowledgeDraft = {
  category: BrainKnowledgeCategory;
  title: string;
  statement: string;
  body: string;
  source_ref: string;
  observed_at: string;
  folder: string;
  approved: true;
  scope?: 'shared' | 'personal';
  supersedes_claim_id?: string;
  page_type?: string;
  visibility?: 'org' | 'team' | 'role' | 'private';
  visibility_team_key?: string;
  review_ttl?: number;
  decision_context?: {
    rationale: string;
    alternatives_considered?: string[];
  };
  chunk_overflow?: boolean;
};

export async function proposeBrainKnowledge(
  draft: BrainKnowledgeDraft
): Promise<BrainKnowledgeResult> {
  return parseBrainKnowledgeResult(
    await requestJson<unknown>(`${BASE}/knowledge/`, {
      method: 'POST',
      body: JSON.stringify(draft),
    })
  );
}

export type BrainKnowledgeInput =
  | { mode: 'paste'; text: string; observed_on?: string }
  | { mode: 'transcript'; text: string; title?: string; observed_on?: string }
  | { mode: 'page'; url: string; observed_on?: string }
  | { mode: 'file'; file: File; observed_on?: string };

const FACT_RELATIONS = new Set(['duplicate', 'may_contradict', 'related']);

const categoryDecision = z.object({
  status: z.enum(['suggested', 'review', 'unavailable']),
  choice: z.string().nullable(),
  probability: z.number().min(0).max(1).nullable(),
  model: z.string().nullable(),
  skip_reason: z.string(),
});

export function parseBrainKnowledgePrepared(payload: unknown): BrainKnowledgePrepared {
  const body = row(payload, 'prepared knowledge');
  const source = row(body.source, 'prepared knowledge.source');
  const suggestion = row(body.suggestion, 'prepared knowledge.suggestion');
  const placement = row(body.placement, 'prepared knowledge.placement');
  const decision = categoryDecision.nullish().parse(suggestion.category_decision);
  if (decision?.status === 'suggested' && (decision.choice !== suggestion.category || decision.probability === null)) {
    throw new Error('Brain response: category decision does not match the suggested placement');
  }
  return {
    source: {
      kind: oneOf(
        source,
        'kind',
        'source',
        new Set<KnowledgeSourceMode>(['paste', 'file', 'transcript', 'page'])
      ),
      text: text(source, 'text', 'source'),
      source_ref: text(source, 'source_ref', 'source'),
      observed_on: text(source, 'observed_on', 'source'),
      title_hint: optionalText(source, 'title_hint'),
      original_chars: whole(source, 'original_chars', 'source'),
      truncated: source.truncated === true,
      notes: list(source, 'notes', 'source').filter(
        (note): note is string => typeof note === 'string'
      ),
    },
    suggestion: {
      category_decision: decision,
      statement_source: z.enum(['workspace_model', 'source_sentence']).optional().parse(suggestion.statement_source),
      category: oneOf(suggestion, 'category', 'suggestion', KNOWLEDGE_CATEGORIES),
      category_label: text(suggestion, 'category_label', 'suggestion'),
      folder: text(suggestion, 'folder', 'suggestion'),
      title: text(suggestion, 'title', 'suggestion'),
      statement: text(suggestion, 'statement', 'suggestion'),
      scope: oneOf(
        suggestion,
        'scope',
        'suggestion',
        new Set<'shared' | 'personal'>(['shared', 'personal'])
      ),
      scope_reason: text(suggestion, 'scope_reason', 'suggestion'),
      ambiguous: suggestion.ambiguous === true,
      confidence: oneOf(
        suggestion,
        'confidence',
        'suggestion',
        new Set<'high' | 'medium' | 'low'>(['high', 'medium', 'low'])
      ),
      reason: text(suggestion, 'reason', 'suggestion'),
      engine: oneOf(
        suggestion,
        'engine',
        'suggestion',
        new Set<'aria' | 'keywords'>(['aria', 'keywords'])
      ),
      fallback_reason: optionalText(suggestion, 'fallback_reason'),
      replaces: list(suggestion, 'replaces', 'suggestion').filter(
        (id): id is string => typeof id === 'string'
      ),
    },
    placement: {
      ...parsePlacement(placement, 'prepared knowledge.placement'),
      label: text(placement, 'label', 'placement'),
    },
    related: list(body, 'related', 'prepared knowledge').map((raw, i) => {
      const fact = row(raw, `related[${i}]`);
      return {
        claim_id: text(fact, 'claim_id', 'related'),
        page_slug: text(fact, 'page_slug', 'related'),
        page_title: text(fact, 'page_title', 'related'),
        text: text(fact, 'text', 'related'),
        observed_at: text(fact, 'observed_at', 'related'),
        source_ref: text(fact, 'source_ref', 'related'),
        relation: oneOf(
          fact,
          'relation',
          'related',
          FACT_RELATIONS as Set<BrainRelatedFact['relation']>
        ),
        status: optionalText(fact, 'status'),
      };
    }),
    owner: parseOwner(body.owner) ?? { ref: '', name: '' },
  };
}

/** Read what a person brought and ask Binah where it belongs. Writes nothing. */
export async function prepareBrainKnowledge(
  input: BrainKnowledgeInput,
  signal?: AbortSignal
): Promise<BrainKnowledgePrepared> {
  let body: BodyInit;
  if (input.mode === 'file') {
    const form = new FormData();
    form.append('mode', 'file');
    form.append('file', input.file);
    if (input.observed_on) form.append('observed_on', input.observed_on);
    body = form;
  } else {
    body = JSON.stringify(input);
  }
  return parseBrainKnowledgePrepared(
    await requestJson<unknown>(`${BASE}/knowledge/prepare/`, { method: 'POST', body, signal })
  );
}

export function parseBrainRetirements(payload: unknown): BrainRetirement[] {
  return list(row(payload, 'retirements'), 'retirements', 'response').map((raw, i) => {
    const where = `retirements[${i}]`;
    const item = row(raw, where);
    const replacement = row(item.replacement, `${where}.replacement`);
    return {
      claim_id: text(item, 'claim_id', where),
      text: text(item, 'text', where),
      source_ref: text(item, 'source_ref', where),
      observed_at: text(item, 'observed_at', where),
      page_slug: text(item, 'page_slug', where),
      page_title: text(item, 'page_title', where),
      can_retire: item.can_retire === true,
      replacement: {
        claim_id: text(replacement, 'claim_id', where),
        text: text(replacement, 'text', where),
        status: text(replacement, 'status', where),
        source_ref: text(replacement, 'source_ref', where),
        observed_at: text(replacement, 'observed_at', where),
        page_slug: text(replacement, 'page_slug', where),
        page_title: text(replacement, 'page_title', where),
        author_name: optionalText(replacement, 'author_name'),
      },
    };
  });
}

export async function fetchBrainRetirements(): Promise<BrainRetirement[]> {
  return parseBrainRetirements(await requestJson<unknown>(`${BASE}/retirements/`));
}

export async function decideBrainRetirement(
  claimId: string,
  decision: 'retire' | 'keep',
  reason = ''
): Promise<void> {
  await requestJson<unknown>(`${BASE}/retirements/decide/`, {
    method: 'POST',
    body: JSON.stringify({ claim_id: claimId, decision, reason }),
  });
}

export async function fetchBrainCorePack(signal?: AbortSignal): Promise<BrainCorePackStatus> {
  const body = row(await requestJson<unknown>(`${BASE}/core-pack/`, { signal }), 'core-pack');
  return {
    digest: text(body, 'digest', 'core-pack'),
    token_count: whole(body, 'token_count', 'core-pack'),
    cap: positiveWhole(body, 'cap', 'core-pack'),
    cap_source: text(body, 'cap_source', 'core-pack'),
    empty_reason: optionalText(body, 'empty_reason'),
    drafts_enabled: body.drafts_enabled === true,
    publish_on_accept_enabled: body.publish_on_accept_enabled === true,
    pages: list(body, 'pages', 'core-pack').map((raw, i) => {
      const p = row(raw, `core-pack.pages[${i}]`);
      return {
        page_id: text(p, 'page_id', 'core-pack.page'),
        slug: text(p, 'slug', 'core-pack.page'),
        page_type: text(p, 'page_type', 'core-pack.page'),
        title: text(p, 'title', 'core-pack.page'),
        body: optionalText(p, 'body'),
        visibility: text(p, 'visibility', 'core-pack.page'),
        as_of: text(p, 'as_of', 'core-pack.page'),
        revision_ref: text(p, 'revision_ref', 'core-pack.page'),
      };
    }),
    eligible_candidates: list(body, 'eligible_candidates', 'core-pack').map((raw, i) => {
      const c = row(raw, `core-pack.eligible_candidates[${i}]`);
      return {
        page_id: text(c, 'page_id', 'core-pack.candidate'),
        slug: text(c, 'slug', 'core-pack.candidate'),
        title: text(c, 'title', 'core-pack.candidate'),
        page_type: text(c, 'page_type', 'core-pack.candidate'),
        always_on: c.always_on === true,
        tokens: whole(c, 'tokens', 'core-pack.candidate'),
      };
    }),
  };
}

export async function toggleBrainPageAlwaysOn(
  slug: string,
  alwaysOn: boolean,
  replaceExisting = false
): Promise<BrainAlwaysOnToggleResult> {
  const body = row(
    await requestJson<unknown>(`${BASE}/pages/${encodeURIComponent(slug)}/always-on/`, {
      method: 'POST',
      body: JSON.stringify({ always_on: alwaysOn, replace_existing: replaceExisting }),
    }),
    'always-on'
  );
  return {
    page_id: text(body, 'page_id', 'always-on'),
    slug: text(body, 'slug', 'always-on'),
    page_type: text(body, 'page_type', 'always-on'),
    always_on: body.always_on === true,
    replaced_slug: typeof body.replaced_slug === 'string' ? body.replaced_slug : null,
    core_token_count: whole(body, 'core_token_count', 'always-on'),
    core_token_cap: positiveWhole(body, 'core_token_cap', 'always-on'),
  };
}

export async function verifyBrainPage(
  slug: string,
  options?: { reviewTtl?: number; reason?: string }
): Promise<BrainVerifyPageResult> {
  const payload: Record<string, unknown> = {};
  if (options?.reviewTtl !== undefined) payload.review_ttl = options.reviewTtl;
  if (options?.reason) payload.reason = options.reason;
  const body = row(
    await requestJson<unknown>(`${BASE}/pages/${encodeURIComponent(slug)}/verify/`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
    'verify'
  );
  return {
    page_id: text(body, 'page_id', 'verify'),
    slug: text(body, 'slug', 'verify'),
    last_verified: text(body, 'last_verified', 'verify'),
    review_ttl: positiveWhole(body, 'review_ttl', 'verify'),
    confidence: optionalText(body, 'confidence'),
    revision_version: positiveWhole(body, 'revision_version', 'verify'),
  };
}

export async function fetchBrainPages(signal?: AbortSignal): Promise<BrainPageSummary[]> {
  return parseBrainPages(await requestJson<unknown>(`${BASE}/pages/`, { signal }));
}

export async function applyBrainDreamingLinks(limit = 50): Promise<BrainApplyTendingLinksResult> {
  const body = row(
    await requestJson<unknown>(`${BASE}/dreaming/apply-links/`, {
      method: 'POST',
      body: JSON.stringify({ limit }),
    }),
    'apply-links'
  );
  return {
    accepted_count: whole(body, 'accepted_count', 'apply-links'),
    accepted_slugs: list(body, 'accepted_slugs', 'apply-links').filter(
      (s): s is string => typeof s === 'string'
    ),
    skipped_held_count: whole(body, 'skipped_held_count', 'apply-links'),
    skipped_stale_count: whole(body, 'skipped_stale_count', 'apply-links'),
  };
}

