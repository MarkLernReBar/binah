import { z } from 'zod';
import { BRAIN_PAGE_TYPE_SET } from './brainContracts';
import type {
  BrainAuthorKind,
  BrainClaimSnapshot,
  BrainConfidence,
  BrainPageSnapshot,
  BrainProposalPreview,
  BrainProposalSelection,
  BrainSourceState,
} from './brainContracts';

export type Row = Record<string, unknown>;

export function row(value: unknown, where: string): Row {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    throw new Error(`Brain response: ${where} is not an object`);
  }
  return value as Row;
}

export function text(source: Row, key: string, where: string): string {
  const value = source[key];
  if (typeof value !== 'string') throw new Error(`Brain response: ${where}.${key} is not text`);
  return value;
}

export function whole(source: Row, key: string, where: string): number {
  const value = source[key];
  if (typeof value !== 'number' || !Number.isInteger(value)) {
    throw new Error(`Brain response: ${where}.${key} is not a whole number`);
  }
  return value;
}

export function positiveWhole(source: Row, key: string, where: string): number {
  const value = whole(source, key, where);
  if (value < 1) throw new Error(`Brain response: ${where}.${key} is not positive`);
  return value;
}

export function list(source: Row, key: string, where: string): unknown[] {
  const value = source[key];
  if (!Array.isArray(value)) throw new Error(`Brain response: ${where}.${key} is not a list`);
  return value;
}

function boolean(source: Row, key: string, where: string): boolean {
  const value = source[key];
  if (typeof value !== 'boolean') throw new Error(`Brain response: ${where}.${key} is not boolean`);
  return value;
}

function nullableText(source: Row, key: string, where: string): string | null {
  const value = source[key];
  if (value !== null && typeof value !== 'string') {
    throw new Error(`Brain response: ${where}.${key} is not text or null`);
  }
  return value;
}

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const DATETIME_PATTERN = /(?:Z|[+-]\d{2}:\d{2})$/;
const TOKEN_PATTERN = /^bp1:[0-9a-f]{64}$/;
const CONFIDENCES = new Set<BrainConfidence>(['', 'high', 'medium', 'low']);
const AUTHOR_KINDS = new Set<BrainAuthorKind>(['agent', 'member', 'system']);

export function uuid(source: Row, key: string, where: string): string {
  const value = text(source, key, where);
  if (!UUID_PATTERN.test(value)) throw new Error(`Brain response: ${where}.${key} is not a UUID`);
  return value;
}

export function nullableUuid(source: Row, key: string, where: string): string | null {
  const value = source[key];
  if (value === null) return null;
  return uuid(source, key, where);
}

export function dateTime(source: Row, key: string, where: string): string {
  const value = text(source, key, where);
  if (!DATETIME_PATTERN.test(value) || Number.isNaN(Date.parse(value))) {
    throw new Error(`Brain response: ${where}.${key} is not a timezone-qualified date`);
  }
  return value;
}

export function oneOf<T extends string>(
  source: Row,
  key: string,
  where: string,
  choices: ReadonlySet<T>
): T {
  const value = text(source, key, where);
  if (!choices.has(value as T)) throw new Error(`Brain response: ${where}.${key} is invalid`);
  return value as T;
}

export function unique(values: string[], where: string): string[] {
  if (new Set(values).size !== values.length) {
    throw new Error(`Brain response: ${where} contains duplicate ids`);
  }
  return values;
}

export function parseClaimSnapshot(raw: unknown, where: string): BrainClaimSnapshot {
  const claim = row(raw, where);
  const claimText = text(claim, 'text', where);
  const sourceRef = text(claim, 'source_ref', where);
  if (!claimText) throw new Error(`Brain response: ${where}.text is empty`);
  if (!sourceRef) throw new Error(`Brain response: ${where}.source_ref is empty`);
  return {
    claim_id: uuid(claim, 'claim_id', where),
    text: claimText,
    source_ref: sourceRef,
    observed_at: dateTime(claim, 'observed_at', where),
    confidence: oneOf(claim, 'confidence', where, CONFIDENCES),
  };
}

const sourceStateSchema = z
  .object({
    as_of: z.iso.datetime({ offset: true }),
    source_refs: z.array(z.union([z.string(), z.record(z.string(), z.json())])).nullable(),
    confidence: z.enum(['', 'human-stated', 'agent-inferred', 'unverified']),
    last_verified: z.iso.date().nullable(),
    review_ttl: z
      .number()
      .refine(value => Number.isInteger(value) && value > 0)
      .nullable(),
  })
  .strict();

function sourceInstant(value: string): string {
  z.iso.datetime({ offset: true }).parse(value);
  // Date only measures milliseconds. Compare whole seconds and the complete fraction
  // separately so backend microseconds survive timezone normalization.
  const fraction = value.match(/\.(\d+)/)?.[1] ?? '';
  const seconds = Date.parse(value.replace(/\.\d+/, ''));
  return `${seconds}:${fraction.replace(/0+$/, '')}`;
}

function parseSourceState(raw: unknown, asOf: string): BrainSourceState | null {
  if (raw === null) return null;
  const state = sourceStateSchema.parse(raw);
  if (sourceInstant(state.as_of) !== sourceInstant(asOf)) {
    throw new Error('Brain response: source state date differs from snapshot');
  }
  return state;
}

function parseSnapshot(raw: unknown, where: string): BrainPageSnapshot {
  const snapshot = row(raw, where);
  const title = text(snapshot, 'title', where);
  if (!title) throw new Error(`Brain response: ${where}.title is empty`);
  const claims = list(snapshot, 'claims', where).map((claim, index) =>
    parseClaimSnapshot(claim, `${where}.claims[${index}]`)
  );
  unique(
    claims.map(claim => claim.claim_id),
    `${where}.claims`
  );
  return {
    ...(snapshot.source_state === undefined
      ? {}
      : { source_state: parseSourceState(snapshot.source_state, text(snapshot, 'as_of', where)) }),
    ...(snapshot.business_metadata === undefined
      ? {}
      : { business_metadata: parseBusinessMetadata(snapshot.business_metadata) }),
    page_type: oneOf(snapshot, 'page_type', where, BRAIN_PAGE_TYPE_SET),
    title,
    body: text(snapshot, 'body', where),
    as_of: dateTime(snapshot, 'as_of', where),
    claims,
  };
}

export function exactClaim(left: BrainClaimSnapshot, right: BrainClaimSnapshot): boolean {
  return (
    left.claim_id === right.claim_id &&
    left.text === right.text &&
    left.source_ref === right.source_ref &&
    left.observed_at === right.observed_at &&
    left.confidence === right.confidence
  );
}

function sameIds(actual: string[], expected: string[]): boolean {
  return (
    actual.length === expected.length && actual.every((value, index) => value === expected[index])
  );
}

export function assertSelectionMatches(
  selection: BrainProposalSelection,
  preview: BrainProposalPreview
): void {
  const target = preview.target;
  if (target.kind !== selection.kind) {
    throw new Error('Brain response: preview target does not match the selected proposal');
  }
  if (selection.kind === 'page') {
    if (
      target.page_id !== selection.page_id ||
      target.proposal_id !== selection.page_id ||
      target.with_claims !== selection.with_claims
    ) {
      throw new Error('Brain response: preview target does not match the selected page');
    }
    return;
  }
  if (selection.kind === 'claim') {
    if (target.proposal_id !== selection.claim_id || target.page_slug !== selection.page_slug) {
      throw new Error('Brain response: preview target does not match the selected claim');
    }
    return;
  }
  if (target.page_id !== selection.page_id || target.proposal_id !== selection.edit_id) {
    throw new Error('Brain response: preview target does not match the selected edit');
  }
}

/** Parse one complete proposal. Any missing or inconsistent field refuses the review. */
export function parseBrainProposalPreview(
  payload: unknown,
  selection: BrainProposalSelection
): BrainProposalPreview {
  const source = row(payload, 'preview');
  const schemaVersion = text(source, 'schema_version', 'preview');
  if (
    schemaVersion !== 'brain-proposal-preview.v1' &&
    schemaVersion !== 'brain-proposal-preview.v2'
  ) {
    throw new Error('Brain response: preview schema_version is unsupported');
  }
  if (source.complete !== true) throw new Error('Brain response: preview is incomplete');

  const targetSource = row(source.target, 'preview.target');
  const kind = text(targetSource, 'kind', 'preview.target');
  if (kind !== 'page' && kind !== 'claim' && kind !== 'edit') {
    throw new Error('Brain response: preview.target.kind is invalid');
  }
  const commonTarget = {
    page_id: uuid(targetSource, 'page_id', 'preview.target'),
    page_slug: text(targetSource, 'page_slug', 'preview.target'),
    proposal_id: uuid(targetSource, 'proposal_id', 'preview.target'),
  };
  if (!commonTarget.page_slug) throw new Error('Brain response: preview.target.page_slug is empty');
  const target =
    kind === 'page'
      ? ({
          kind,
          ...commonTarget,
          with_claims: boolean(targetSource, 'with_claims', 'preview.target'),
        } as const)
      : (() => {
          if (targetSource.with_claims !== null) {
            throw new Error('Brain response: preview.target.with_claims must be null');
          }
          return { kind, ...commonTarget, with_claims: null } as const;
        })();
  if (kind === 'page' && target.proposal_id !== target.page_id) {
    throw new Error('Brain response: page proposal id does not match page id');
  }

  const proposerSource = row(source.proposer, 'preview.proposer');
  const actorRef = nullableText(proposerSource, 'actor_ref', 'preview.proposer');
  const authorKindValue = proposerSource.kind;
  const authorKind =
    authorKindValue === null
      ? null
      : oneOf(proposerSource, 'kind', 'preview.proposer', AUTHOR_KINDS);
  const proposer = {
    actor_ref: actorRef,
    kind: authorKind,
    proposed_at: dateTime(proposerSource, 'proposed_at', 'preview.proposer'),
  };
  if (actorRef === '') throw new Error('Brain response: preview.proposer.actor_ref is empty');

  const baseSource = row(source.base, 'preview.base');
  const baseKind = text(baseSource, 'kind', 'preview.base');
  const base =
    baseKind === 'absent'
      ? (() => {
          if (
            whole(baseSource, 'version', 'preview.base') !== 0 ||
            baseSource.revision_id !== null ||
            baseSource.content !== null
          ) {
            throw new Error('Brain response: absent preview base is inconsistent');
          }
          return {
            kind: 'absent',
            version: 0,
            revision_id: null,
            content: null,
          } as const;
        })()
      : baseKind === 'revision'
        ? ({
            kind: 'revision',
            version: positiveWhole(baseSource, 'version', 'preview.base'),
            revision_id: uuid(baseSource, 'revision_id', 'preview.base'),
            content: parseSnapshot(baseSource.content, 'preview.base.content'),
          } as const)
        : (() => {
            throw new Error('Brain response: preview.base.kind is invalid');
          })();

  const proposed = parseSnapshot(source.proposed, 'preview.proposed');
  if (
    schemaVersion === 'brain-proposal-preview.v2' &&
    (!proposed.business_metadata || (base.kind === 'revision' && !base.content.business_metadata))
  ) {
    throw new Error('Brain response: typed page metadata is missing');
  }
  const deferredClaims = list(source, 'deferred_claims', 'preview').map((claim, index) =>
    parseClaimSnapshot(claim, `preview.deferred_claims[${index}]`)
  );
  unique(
    deferredClaims.map(claim => claim.claim_id),
    'preview.deferred_claims'
  );

  const diffSource = row(source.diff, 'preview.diff');
  const diff = {
    title_changed: boolean(diffSource, 'title_changed', 'preview.diff'),
    body_changed: boolean(diffSource, 'body_changed', 'preview.diff'),
    title_unified: text(diffSource, 'title_unified', 'preview.diff'),
    body_unified: text(diffSource, 'body_unified', 'preview.diff'),
    claims_added: unique(
      list(diffSource, 'claims_added', 'preview.diff').map((raw, index) =>
        uuid({ value: raw }, 'value', `preview.diff.claims_added[${index}]`)
      ),
      'preview.diff.claims_added'
    ),
    claims_removed: unique(
      list(diffSource, 'claims_removed', 'preview.diff').map((raw, index) =>
        uuid({ value: raw }, 'value', `preview.diff.claims_removed[${index}]`)
      ),
      'preview.diff.claims_removed'
    ),
  };
  const token = text(source, 'preview_token', 'preview');
  if (!TOKEN_PATTERN.test(token))
    throw new Error('Brain response: preview.preview_token is invalid');

  const reason = nullableText(source, 'reason', 'preview');
  const preview: BrainProposalPreview = {
    schema_version: schemaVersion,
    complete: true,
    target,
    proposer,
    reason,
    base,
    proposed,
    deferred_claims: deferredClaims,
    diff,
    preview_token: token,
  };

  if (kind !== 'page' && base.kind !== 'revision') {
    throw new Error('Brain response: claim and edit previews require a revision base');
  }
  if (kind === 'page' && base.kind !== 'absent') {
    throw new Error('Brain response: a new page preview must have an absent base');
  }
  if (kind !== 'edit' && reason !== null) {
    throw new Error('Brain response: only edit previews may have a reason');
  }
  if (kind === 'edit' && (!reason || !reason.trim())) {
    throw new Error('Brain response: edit preview reason is empty');
  }
  if (kind === 'claim' && (proposer.actor_ref !== null || proposer.kind !== null)) {
    throw new Error('Brain response: claim proposer metadata was invented');
  }
  if (kind === 'page' && proposer.kind === null) {
    throw new Error('Brain response: page proposer kind is missing');
  }
  if (kind === 'edit' && proposer.kind !== null) {
    throw new Error('Brain response: edit proposer kind is not recorded');
  }
  if (kind === 'edit' && proposer.actor_ref === null) {
    throw new Error('Brain response: edit proposer is missing');
  }
  if (target.kind === 'page' && target.with_claims === false && proposed.claims.length !== 0) {
    throw new Error('Brain response: excluded claims appear in the proposed result');
  }
  if ((target.kind !== 'page' || target.with_claims) && deferredClaims.length !== 0) {
    throw new Error('Brain response: deferred claims are not valid for this preview mode');
  }
  const deferredIds = new Set(deferredClaims.map(claim => claim.claim_id));
  if (proposed.claims.some(claim => deferredIds.has(claim.claim_id))) {
    throw new Error('Brain response: one claim is both included and deferred');
  }

  const baseSnapshot = base.kind === 'revision' ? base.content : null;
  const baseClaims = baseSnapshot?.claims ?? [];
  const baseById = new Map(baseClaims.map(claim => [claim.claim_id, claim]));
  const proposedById = new Map(proposed.claims.map(claim => [claim.claim_id, claim]));
  for (const [claimId, baseClaim] of baseById) {
    const proposedClaim = proposedById.get(claimId);
    if (proposedClaim && !exactClaim(baseClaim, proposedClaim)) {
      throw new Error('Brain response: an unchanged claim changed attributes');
    }
  }
  const expectedAdded = proposed.claims
    .filter(claim => !baseById.has(claim.claim_id))
    .map(claim => claim.claim_id);
  const expectedRemoved = baseClaims
    .filter(claim => !proposedById.has(claim.claim_id))
    .map(claim => claim.claim_id);
  if (
    !sameIds(diff.claims_added, expectedAdded) ||
    !sameIds(diff.claims_removed, expectedRemoved)
  ) {
    throw new Error('Brain response: claim membership diff is inconsistent');
  }
  const baseTitle = baseSnapshot?.title ?? '';
  const baseBody = baseSnapshot?.body ?? '';
  if (
    baseSnapshot &&
    (proposed.page_type !== baseSnapshot.page_type ||
      (proposed.as_of !== baseSnapshot.as_of && !(kind === 'edit' && proposed.source_state)))
  ) {
    throw new Error('Brain response: immutable page snapshot fields changed');
  }
  if (diff.title_changed !== (baseTitle !== proposed.title)) {
    throw new Error('Brain response: title change flag is inconsistent');
  }
  if (diff.body_changed !== (baseBody !== proposed.body)) {
    throw new Error('Brain response: body change flag is inconsistent');
  }
  if (
    kind === 'claim' &&
    (!proposedById.has(target.proposal_id) || baseById.has(target.proposal_id))
  ) {
    throw new Error('Brain response: selected claim is not the added claim');
  }
  if (kind === 'edit' && (expectedAdded.length || expectedRemoved.length)) {
    throw new Error('Brain response: edit preview changes claim membership');
  }

  assertSelectionMatches(selection, preview);
  return preview;
}

const businessMetadataSchema = z
  .object({
    schema_version: z.literal(1),
    type: z.literal('voice-and-rules'),
    owner: z.string().trim().min(1).max(200),
    sources: z
      .array(z.string().uuid())
      .max(10)
      .refine(values => new Set(values).size === values.length),
    confidence: z.enum(['human-stated', 'agent-inferred', 'unverified']),
    last_verified: z.string().date().nullable(),
    review_ttl: z.number().int().min(1).max(3650).nullable(),
    visibility: z.literal('org'),
    supersedes: z.null(),
  })
  .strict()
  .refine(
    value =>
      value.sources.length > 0 ||
      (value.confidence === 'unverified' && value.last_verified === null)
  );

export function parseBusinessMetadata(raw: unknown) {
  // Legacy servers and snapshots did not record this dimension.
  return raw == null ? null : businessMetadataSchema.parse(raw);
}
