import { z } from 'zod';

const text = z.string().min(1);
const token = text.max(512);
export const entityPageReferenceSchema = z
  .string()
  .regex(/^entity-ref:v1:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
export const pageKeySchema = text
  .max(700)
  .refine(
    value =>
      !value.toLowerCase().startsWith('entity-ref:') ||
      entityPageReferenceSchema.safeParse(value).success,
    'invalid entity page address'
  );
const pageKey = pageKeySchema;
const timestamp = z.iso.datetime({ offset: true });
const uuid = z.uuid();
const positive = z.number().int().min(1);
const count = z.number().int().nonnegative();
export const authorityKindSchema = z.enum([
  'accepted_claims',
  'authored_article',
  'native_brain',
  'governed_document',
  'derived_view',
]);
export const businessTypeSchema = z.enum([
  'company',
  'account',
  'person',
  'segment',
  'concept',
  'fact',
  'play',
  'brief',
  'outcome',
  'source',
  'agent',
  'unclassified',
]);
/**
 * A page type's filing group: the six groups the Brain tab arranges its library by.
 *
 * This is a second, finer axis beside `BusinessType`, not a replacement for it: a typed
 * page keeps its `BusinessType` (usually `unclassified`) and carries its page type
 * (`icp`, `positioning`, …) with the group that type files under. The wire sends the
 * lowercase key; the words a person reads live in `GROUP_LABELS` and are bound by
 * `docs/brain-wiki-vocabulary.md`.
 */
export const brainGroupSchema = z.enum([
  'company',
  'market',
  'story',
  'motion',
  'memory',
  'support',
]);
/** How a typed page is kept current: overwritten, evidence-built, or add-only. */
export const brainBehaviourSchema = z.enum(['evergreen', 'learned', 'log']);
/**
 * The page type a native Brain page carries. Strict and complete: the wire either sends
 * all four members or sends none, so an unknown group or behaviour fails the read rather
 * than silently dropping the page into Unclassified.
 */
export const brainTypeSchema = z.strictObject({
  key: text,
  label: text,
  group: brainGroupSchema,
  behaviour: brainBehaviourSchema,
});
export const acceptedSetSchema = z.strictObject({
  kind: z.literal('accepted_set'),
  page_key: pageKey,
  current_revision_ids: z.array(uuid),
  revision_set_hash: text,
  truncated: z.boolean(),
});
export const acceptedClaimSchema = z.strictObject({
  kind: z.literal('accepted_claim'),
  revision_id: uuid,
});
export const articleRevisionSchema = z.strictObject({
  kind: z.literal('article'),
  subject_key: pageKey,
  revision_number: positive,
});
export const nativeRevisionSchema = z.strictObject({
  kind: z.literal('native'),
  page_id: uuid,
  revision_id: uuid,
  version: positive,
});
export const nativeUnversionedSchema = z.strictObject({
  kind: z.literal('native_unversioned'),
  page_id: uuid,
  content_hash: text,
  reason: z.enum(['immutable_revision_not_recorded', 'current_content_not_revision_bound']),
});
export const documentRevisionSchema = z.strictObject({
  kind: z.literal('document'),
  subject_key: pageKey,
  document_kind: z.enum(['playbook', 'motion_brief']),
  revision: positive,
});
export const derivedRevisionSchema = z.strictObject({
  kind: z.literal('derived'),
  scope_token: token,
  as_of: timestamp,
});
export const revisionRefSchema = z.discriminatedUnion('kind', [
  acceptedSetSchema,
  acceptedClaimSchema,
  articleRevisionSchema,
  nativeRevisionSchema,
  nativeUnversionedSchema,
  documentRevisionSchema,
  derivedRevisionSchema,
]);
export type RevisionRef = z.infer<typeof revisionRefSchema>;
export type AuthorityKind = z.infer<typeof authorityKindSchema>;
export type BusinessType = z.infer<typeof businessTypeSchema>;
export type BrainGroup = z.infer<typeof brainGroupSchema>;
export type BrainBehaviour = z.infer<typeof brainBehaviourSchema>;
export type BrainType = z.infer<typeof brainTypeSchema>;
export type PageKey = string;

function referenceKey(reference: RevisionRef): string | null {
  if (reference.kind === 'article' || reference.kind === 'document') return reference.subject_key;
  if (reference.kind === 'accepted_set') return reference.page_key;
  if (reference.kind === 'native' || reference.kind === 'native_unversioned')
    return `brain:${reference.page_id}`;
  return null;
}

function validBinding(row: {
  page_key: string;
  displayed_revision: RevisionRef;
  current_revision: RevisionRef;
  temporal_basis: string;
}): boolean {
  const identities = [referenceKey(row.displayed_revision), referenceKey(row.current_revision)];
  return (
    identities.every(key => key === null || key === row.page_key) &&
    (row.temporal_basis !== 'current_library' ||
      equalRevision(row.displayed_revision, row.current_revision))
  );
}

const filingSchema = z.strictObject({
  state: z.enum(['classified', 'needs_home']),
  folder: text.nullable(),
  /** `native_type` files a page by its own Brain page type rather than by folder or domain. */
  basis: z.enum(['domain_identity', 'native_folder', 'native_type', 'not_recorded']),
});
const roleStatementSchema = z.strictObject({
  role: text,
  status: z.enum(['accepted', 'proposed']),
  valid_from: timestamp.nullable(),
  valid_to: timestamp.nullable(),
  source_ref: z.string().optional(),
});
const roleProvenanceSchema = z
  .strictObject({
    kind: z.literal('accepted_member_brain_page_ref.v1'),
    accepted_revision_id: uuid,
    source_revision_id: uuid,
    source_ref: text,
    native_page_id: uuid,
    native_revision: z.discriminatedUnion('kind', [nativeRevisionSchema, nativeUnversionedSchema]),
    native_authority: z.literal('native_brain'),
  })
  .refine(row => row.native_revision.page_id === row.native_page_id, {
    message: 'role native identity mismatch',
  });
const classificationSchema = z.strictObject({
  type: businessTypeSchema,
  /**
   * The page type, when the library knows one. Additive and optional: absent means the
   * page keeps the kind grouping it has always had, so a legacy read renders unchanged.
   */
  brain_type: brainTypeSchema.optional(),
  /** Current roles retain their own decision source, separately from the identity binding. */
  roles: z.array(roleStatementSchema).optional(),
  role_provenance: roleProvenanceSchema.optional(),
  basis: z.enum(['domain_identity', 'explicit_native_type', 'authored_metadata', 'not_recorded']),
  reference: revisionRefSchema.nullable(),
  filing: filingSchema,
});
const eligibilitySchema = z.strictObject({
  library_readable: z.literal(true),
  canonical_claim_context: z.boolean(),
  authored_context: z.enum(['eligible', 'agent_approval_required', 'not_applicable']),
  authority_label: text,
});
const revisionKinds: Record<AuthorityKind, readonly RevisionRef['kind'][]> = {
  accepted_claims: ['accepted_set', 'accepted_claim'],
  authored_article: ['article'],
  native_brain: ['native', 'native_unversioned'],
  governed_document: ['document'],
  derived_view: ['derived'],
};
export const catalogEntrySchema = z
  .strictObject({
    page_key: pageKey,
    subject_slug: text.nullable(),
    title: text,
    authority_kind: authorityKindSchema,
    classification: classificationSchema,
    eligibility: eligibilitySchema,
    revision: revisionRefSchema,
    updated_at: timestamp.nullable(),
    as_of: timestamp.nullable(),
    matched_fields: z.array(z.enum(['title', 'body'])),
    excerpt: z.string().nullable(),
  })
  .superRefine((row, ctx) => {
    if (!revisionKinds[row.authority_kind].includes(row.revision.kind))
      ctx.addIssue({ code: 'custom', message: 'authority/revision mismatch', path: ['revision'] });
    const ref = row.revision;
    const subject =
      ref.kind === 'article' || ref.kind === 'document'
        ? ref.subject_key
        : ref.kind === 'accepted_set'
          ? ref.page_key
          : ref.kind === 'native' || ref.kind === 'native_unversioned'
            ? `brain:${ref.page_id}`
            : row.page_key;
    if (subject !== row.page_key)
      ctx.addIssue({ code: 'custom', message: 'identity mismatch', path: ['page_key'] });
    if (row.eligibility.canonical_claim_context !== (row.authority_kind === 'accepted_claims'))
      ctx.addIssue({ code: 'custom', message: 'authority mismatch', path: ['eligibility'] });
  });
export type CatalogEntry = z.infer<typeof catalogEntrySchema>;

const commonState = {
  version: z.enum(['company_brain_read.v1', 'company_brain_read.v2']),
  scope_token: token,
  library_fingerprint: text,
  observed_at: timestamp,
};
const pageBinding = {
  page_key: pageKey,
  displayed_revision: revisionRefSchema,
  current_revision: revisionRefSchema,
  content_window_index: count,
  body_hash: text,
  link_basis_hash: text,
  temporal_basis: z.enum(['current_library', 'historical_body_current_visibility']),
};
export const pageReadBindingSchema = z
  .strictObject(pageBinding)
  .refine(validBinding, { message: 'page binding identity mismatch' });
export const collectionReadStateSchema = z.strictObject({
  ...commonState,
  kind: z.literal('collection'),
  purpose: z.enum(['catalog', 'changes', 'history', 'resolve']),
  query_hash: text,
});
export const pageReadStateSchema = z
  .strictObject({
    ...commonState,
    ...pageBinding,
    kind: z.literal('page'),
  })
  .refine(validBinding, { message: 'page binding identity mismatch' });
export const batchLinkReadStateSchema = z
  .strictObject({
    ...commonState,
    kind: z.literal('batch_links'),
    query_hash: text,
    sources: z.array(pageReadBindingSchema).min(1).max(50),
  })
  .superRefine((row, ctx) => {
    const keys = row.sources.map(
      source =>
        `${source.page_key}:${JSON.stringify(source.displayed_revision)}:${source.content_window_index}`
    );
    if (new Set(keys).size !== keys.length)
      ctx.addIssue({ code: 'custom', message: 'duplicate source binding', path: ['sources'] });
  });
export const batchLinkRequestSchema = z
  .strictObject({
    sources: z.array(pageReadStateSchema).min(1).max(50),
    direction: z.enum(['outgoing', 'incoming', 'graph']),
    depth: z.union([z.literal(1), z.literal(2)]),
    limit: z.number().int().min(1).max(100),
    cursor: token.nullable(),
  })
  .refine(
    row =>
      new Set(
        row.sources.map(
          source =>
            `${source.page_key}:${JSON.stringify(source.displayed_revision)}:${source.content_window_index}`
        )
      ).size === row.sources.length,
    { message: 'duplicate source binding' }
  );
export type BatchLinkRequest = z.infer<typeof batchLinkRequestSchema>;

export const readStateSchema = z.discriminatedUnion('kind', [
  collectionReadStateSchema,
  pageReadStateSchema,
  batchLinkReadStateSchema,
]);
export type PageReadBinding = z.infer<typeof pageReadBindingSchema>;
export type CollectionReadState = z.infer<typeof collectionReadStateSchema>;
export type PageReadState = z.infer<typeof pageReadStateSchema>;
export type BatchLinkReadState = z.infer<typeof batchLinkReadStateSchema>;
export type ReadState = z.infer<typeof readStateSchema>;

export const catalogPaginationSchema = z
  .strictObject({ limit: positive.max(100), next_cursor: token.nullable(), complete: z.boolean() })
  .refine(row => row.complete === (row.next_cursor === null), {
    message: 'continuation mismatch',
    path: ['next_cursor'],
  });
export const catalogReceiptSchema = z.strictObject({ receipt_id: uuid, request_id: text });
export const facetRowSchema = z
  .strictObject({
    key: text,
    label: text,
    count: count.nullable(),
    count_basis: z.enum(['exact', 'lower_bound', 'not_measured']),
  })
  .refine(row => (row.count === null) === (row.count_basis === 'not_measured'), {
    message: 'count basis mismatch',
    path: ['count_basis'],
  });
const facetsSchema = z
  .strictObject({
    scope: z.literal('filtered_library'),
    basis_hash: text,
    classifications: z.array(facetRowSchema),
    authorities: z.array(facetRowSchema),
    filing: z.array(facetRowSchema),
    complete: z.boolean(),
    next_cursor: token.nullable(),
  })
  .superRefine((row, ctx) => {
    if (row.complete !== (row.next_cursor === null))
      ctx.addIssue({
        code: 'custom',
        message: 'facet continuation mismatch',
        path: ['next_cursor'],
      });
    if (
      [...row.classifications, ...row.authorities, ...row.filing].some(
        facet => (facet.count_basis === 'exact') !== row.complete
      )
    )
      ctx.addIssue({ code: 'custom', message: 'facet completeness mismatch', path: ['complete'] });
  });
const countsSchema = z
  .strictObject({
    library_pages: count.nullable(),
    counts_complete: z.boolean(),
    by_authority: z.array(facetRowSchema),
  })
  .refine(row => row.counts_complete === (row.library_pages !== null), {
    message: 'count completeness mismatch',
    path: ['counts_complete'],
  });
export const catalogAnswerBoundSchema = z.strictObject({
  bound_seconds: z.number().positive(),
  elapsed_seconds: z.number().nonnegative(),
  overhead_seconds: z.number().nonnegative(),
  closing_check: z.enum(['verified', 'skipped_over_bound', 'skipped_nothing_scanned']),
  entries_stop: z.enum([
    'library_exhausted',
    'limit_reached',
    'deadline_expired',
    'budget_spent',
    'page_deferred',
    'governed_document_held',
    'facets_continuation',
    'recent_window_exhausted',
  ]),
  /** Present when the server read only the most recent revisions of a large organization. */
  recent_window: z
    .strictObject({
      revisions_considered: z.number().int().min(1),
      older_revisions_not_loaded: z.boolean(),
    })
    .nullish(),
});
export function matchingCatalogVersion(row: {
  schema_version: string;
  read_state: { version: string };
}): boolean {
  return (
    row.schema_version ===
    (row.read_state.version === 'company_brain_read.v2'
      ? 'company_brain_catalog.v2'
      : 'company_brain_catalog.v1')
  );
}
export const catalogPageSchema = z
  .strictObject({
    schema_version: z.enum(['company_brain_catalog.v1', 'company_brain_catalog.v2']),
    entries: z.array(catalogEntrySchema),
    counts: countsSchema,
    pagination: catalogPaginationSchema,
    read_state: collectionReadStateSchema,
    receipt: catalogReceiptSchema,
    facets: facetsSchema,
    answer_bound: catalogAnswerBoundSchema.optional(),
  })
  .refine(matchingCatalogVersion, { message: 'identity format mismatch' })
  .refine(row => row.read_state.purpose === 'catalog', {
    message: 'catalog binding required',
    path: ['read_state'],
  });
export type CatalogPage = z.infer<typeof catalogPageSchema>;
export type CatalogPagination = z.infer<typeof catalogPaginationSchema>;
export type CatalogReceipt = z.infer<typeof catalogReceiptSchema>;

const citationSchema = z.strictObject({
  revision_id: uuid,
  source_ref: text,
  observed_at: timestamp,
});
export const textSpanSchema = z
  .strictObject({
    start: count,
    end: count,
    complete: z.boolean(),
  })
  .refine(row => row.end >= row.start, { message: 'reversed text span' });
function validTextSpan(text: string, span: z.infer<typeof textSpanSchema>): boolean {
  return span.end === span.start + [...text].length;
}
const fragmentFields = { text: z.string(), text_span: textSpanSchema };
const statementSchema = z
  .strictObject({
    revision: acceptedClaimSchema,
    ...fragmentFields,
    citation: citationSchema,
  })
  .refine(
    row =>
      validTextSpan(row.text, row.text_span) &&
      row.revision.revision_id === row.citation.revision_id,
    { message: 'statement span or citation mismatch' }
  );
const nativeClaimSchema = z
  .strictObject({
    id: uuid,
    ...fragmentFields,
    source_ref: text,
    observed_at: timestamp,
  })
  .refine(row => validTextSpan(row.text, row.text_span), { message: 'text span mismatch' });
const documentSlotSchema = z
  .strictObject({
    key: text,
    text: z.string().nullable(),
    text_span: textSpanSchema.nullable(),
    citations: z.array(citationSchema),
  })
  .refine(
    row =>
      row.text === null
        ? row.text_span === null
        : row.text_span !== null && validTextSpan(row.text, row.text_span),
    { message: 'document text span mismatch' }
  );
const documentComponentSchema = z
  .strictObject({
    field: z.enum([
      'identity',
      'motion_type',
      'status',
      'slot_description',
      'slot_default',
      'slot_type',
      'slot_required',
      'source_binding',
      'chain_stage',
      'exemplar',
      'used_by',
      'freshness',
      'creator',
      'pinned_playbook',
      'resolved_binding',
      'adjustment',
      'approval',
    ]),
    key: text,
    representation: z.enum(['text', 'json']),
    availability: z.enum(['available', 'unavailable']),
    ...fragmentFields,
    citations: z.array(citationSchema),
  })
  .refine(
    row =>
      validTextSpan(row.text, row.text_span) &&
      (row.availability !== 'unavailable' || (!row.text && !row.citations.length)),
    { message: 'document component mismatch' }
  );
export const recordedReasonPreviewSchema = z.strictObject({
  text: z
    .string()
    .refine(value => Array.from(value).length >= 1 && Array.from(value).length <= 2000),
  complete: z.boolean(),
});
export const recordedReasonFragmentSchema = z
  .strictObject(fragmentFields)
  .refine(row => validTextSpan(row.text, row.text_span), { message: 'reason span mismatch' });
const markdownFields = { markdown: z.string(), markdown_span: textSpanSchema };
export const contentSchema = z.discriminatedUnion('kind', [
  z.strictObject({ kind: z.literal('accepted_claims'), statements: z.array(statementSchema) }),
  z
    .strictObject({ kind: z.literal('authored_article'), ...markdownFields })
    .refine(row => validTextSpan(row.markdown, row.markdown_span), {
      message: 'markdown span mismatch',
    }),
  z
    .strictObject({
      kind: z.literal('native_brain'),
      ...markdownFields,
      claims: z.array(nativeClaimSchema),
      revision_reason: recordedReasonFragmentSchema.nullable(),
    })
    .refine(
      row =>
        validTextSpan(row.markdown, row.markdown_span) &&
        (!row.claims.length || row.markdown_span.complete),
      {
        message: 'native body must precede claims',
      }
    ),
  z.strictObject({
    kind: z.literal('governed_document'),
    document_kind: z.enum(['playbook', 'motion_brief']),
    slots: z.array(documentSlotSchema),
    components: z.array(documentComponentSchema),
  }),
  z.strictObject({ kind: z.literal('derived_view'), members: z.array(catalogEntrySchema) }),
]);
export const contentWindowSchema = z
  .strictObject({
    index: count,
    complete: z.boolean(),
    next_cursor: token.nullable(),
  })
  .refine(row => row.complete === (row.next_cursor === null), {
    message: 'content continuation mismatch',
  });
export const ownerActionSchema = z
  .strictObject({
    action: z.enum([
      'article_edit',
      'article_restore',
      'canonical_correction',
      'native_restore',
      'document_open',
    ]),
    owner: z.enum(['wiki_articles', 'accepted_knowledge', 'brain', 'playbook']),
    target: revisionRefSchema,
    base: revisionRefSchema,
    owner_receipt: token.nullable(),
    availability: z.enum(['available', 'disabled']),
    reason: z
      .enum(['read_only', 'unsupported_owner', 'permission_required', 'history_unavailable'])
      .nullable(),
    concurrency: z.enum([
      'server_expected_revision',
      'owner_request_only',
      'owner_latest_at_execution',
      'read_only',
    ]),
  })
  .superRefine((row, ctx) => {
    const rules = {
      article_edit: {
        owner: 'wiki_articles',
        concurrency: 'server_expected_revision',
        kinds: ['article'],
      },
      article_restore: {
        owner: 'wiki_articles',
        concurrency: 'server_expected_revision',
        kinds: ['article'],
      },
      canonical_correction: {
        owner: 'accepted_knowledge',
        concurrency: 'owner_request_only',
        kinds: ['accepted_claim'],
      },
      native_restore: {
        owner: 'brain',
        concurrency: 'owner_latest_at_execution',
        kinds: ['native'],
      },
      document_open: { owner: 'playbook', concurrency: 'read_only', kinds: ['document'] },
    };
    const baseKey = referenceKey(row.base);
    const targetKey = referenceKey(row.target);
    if (baseKey !== null && targetKey !== null && baseKey !== targetKey)
      ctx.addIssue({ code: 'custom', message: 'owner base identity mismatch' });
    const rule = rules[row.action];
    if (
      row.owner !== rule.owner ||
      row.concurrency !== rule.concurrency ||
      !rule.kinds.includes(row.target.kind)
    )
      ctx.addIssue({ code: 'custom', message: 'owner boundary mismatch' });
    if ((row.availability === 'available') !== (row.reason === null))
      ctx.addIssue({ code: 'custom', message: 'availability mismatch' });
    if (row.action.startsWith('article_') && row.availability === 'available' && !row.owner_receipt)
      ctx.addIssue({ code: 'custom', message: 'owner receipt required' });
    if (row.action === 'document_open' && row.availability !== 'disabled')
      ctx.addIssue({ code: 'custom', message: 'unsupported owner' });
  });
export type OwnerAction = z.infer<typeof ownerActionSchema>;
/** The endpoint fields a window-bound `Link` and a library-graph edge share. */
export type LinkEndpoints = {
  origin: 'accepted_relationship' | 'article_mention' | 'native_mention' | 'native_relationship';
  source_page_key: string;
  source_revision: RevisionRef;
  target_page_key: string | null;
  target_revision: RevisionRef | null;
  relationship_type: string | null;
  resolution: 'resolved' | 'unresolved_or_unavailable' | 'ambiguous';
  evidence_revision_id: string | null;
};
/** Endpoint rules shared by window-bound links and library-graph edges (backend `link_endpoints`). */
export function addLinkEndpointIssues(row: LinkEndpoints, ctx: z.RefinementCtx): void {
  const resolved = row.resolution === 'resolved';
  if (
    resolved !== (row.target_page_key !== null && row.target_revision !== null) ||
    (!resolved && (row.target_page_key !== null || row.target_revision !== null))
  )
    ctx.addIssue({ code: 'custom', message: 'target resolution mismatch' });
  const sourceKey = referenceKey(row.source_revision);
  const targetKey = row.target_revision ? referenceKey(row.target_revision) : null;
  if (
    (sourceKey !== null && sourceKey !== row.source_page_key) ||
    (targetKey !== null && targetKey !== row.target_page_key)
  )
    ctx.addIssue({ code: 'custom', message: 'link endpoint identity mismatch' });
  if (
    (row.origin === 'accepted_relationship') !==
    (row.evidence_revision_id !== null && row.relationship_type !== null)
  )
    ctx.addIssue({ code: 'custom', message: 'relationship evidence mismatch' });
}
export const linkSchema = z
  .strictObject({
    origin: z.enum(['accepted_relationship', 'article_mention', 'native_mention']),
    source_page_key: pageKey,
    source_revision: revisionRefSchema,
    source_content_window_index: z.number().int().nonnegative(),
    target_page_key: pageKey.nullable(),
    target_revision: revisionRefSchema.nullable(),
    relationship_type: text.nullable(),
    resolution: z.enum(['resolved', 'unresolved_or_unavailable', 'ambiguous']),
    anchor_text: z.string(),
    context_excerpt: z.string().nullable(),
    evidence_revision_id: uuid.nullable(),
  })
  .superRefine(addLinkEndpointIssues);
export const linkPageSchema = z
  .strictObject({
    links: z.array(linkSchema),
    read_state: z.discriminatedUnion('kind', [pageReadStateSchema, batchLinkReadStateSchema]),
    pagination: catalogPaginationSchema,
    truncated: z.boolean(),
    visible_count: count,
    direction: z.enum(['outgoing', 'incoming', 'graph']),
    history_availability: z.enum(['available', 'historical_graph_not_recorded']),
  })
  .superRefine((row, ctx) => {
    if (row.visible_count !== row.links.length || row.links.length > row.pagination.limit)
      ctx.addIssue({ code: 'custom', message: 'link count mismatch' });
    if (!row.truncated && !row.pagination.complete)
      ctx.addIssue({ code: 'custom', message: 'link completeness mismatch' });
    const sources =
      row.read_state.kind === 'batch_links' ? row.read_state.sources : [row.read_state];
    if (
      row.direction === 'outgoing' &&
      row.links.some(
        link =>
          !sources.some(
            source =>
              source.page_key === link.source_page_key &&
              equalRevision(source.displayed_revision, link.source_revision) &&
              source.content_window_index === link.source_content_window_index
          )
      )
    )
      ctx.addIssue({ code: 'custom', message: 'unbound source', path: ['links'] });
    if (row.history_availability !== 'available' && row.links.length)
      ctx.addIssue({ code: 'custom', message: 'historical graph unavailable', path: ['links'] });
  });
export type Link = z.infer<typeof linkSchema>;
export type LinkPage = z.infer<typeof linkPageSchema>;

export function equalRevision(left: RevisionRef, right: RevisionRef): boolean {
  return (
    JSON.stringify(revisionRefSchema.parse(left)) === JSON.stringify(revisionRefSchema.parse(right))
  );
}
export const readerPageSchema = z
  .strictObject({
    status: z.literal('readable'),
    content_window: contentWindowSchema,
    entry: catalogEntrySchema,
    content: contentSchema,
    properties: z.array(documentSlotSchema),
    links: linkPageSchema,
    actions: z.array(ownerActionSchema),
    alias_from: z.string().nullable(),
    mode: z.enum(['current', 'historical']),
    displayed_revision: revisionRefSchema,
    current_revision: revisionRefSchema,
    previous_revision: revisionRefSchema.nullable(),
    history_scope: z.enum([
      'whole_native_page',
      'article',
      'claim_projection',
      'document',
      'unavailable',
    ]),
    read_state: pageReadStateSchema,
  })
  .superRefine((row, ctx) => {
    if (row.content_window.index !== row.read_state.content_window_index)
      ctx.addIssue({ code: 'custom', message: 'content window index mismatch' });
    if (!equalRevision(row.entry.revision, row.displayed_revision))
      ctx.addIssue({ code: 'custom', message: 'entry/displayed revision mismatch' });
    if (
      row.entry.authority_kind !== row.content.kind ||
      JSON.stringify(row.read_state) !== JSON.stringify(row.links.read_state)
    )
      ctx.addIssue({ code: 'custom', message: 'body/link authority mismatch' });
    if (
      row.entry.page_key !== row.read_state.page_key ||
      !equalRevision(row.displayed_revision, row.read_state.displayed_revision) ||
      !equalRevision(row.current_revision, row.read_state.current_revision)
    )
      ctx.addIssue({ code: 'custom', message: 'revision binding mismatch' });
    if ((row.mode === 'current') !== (row.read_state.temporal_basis === 'current_library'))
      ctx.addIssue({ code: 'custom', message: 'temporal binding mismatch' });
    for (const action of row.actions) {
      const target =
        action.action === 'article_edit' ? row.current_revision : row.displayed_revision;
      if (
        !equalRevision(action.base, row.current_revision) ||
        !equalRevision(action.target, target)
      )
        ctx.addIssue({
          code: 'custom',
          message: 'owner action is not bound to this read',
          path: ['actions'],
        });
    }
  });
export type ReaderPage = z.infer<typeof readerPageSchema>;
export const readerPendingSchema = z.strictObject({
  schema_version: z.literal('company_brain_catalog.v2').optional(),
  status: z.literal('incomplete'),
  phase: z.literal('verification'),
  next_cursor: token,
  scope_token: token,
});
export const readerResultSchema = z.discriminatedUnion('status', [
  readerPageSchema,
  readerPendingSchema,
]);
export type ReaderResult = z.infer<typeof readerResultSchema>;
export const revisionSummarySchema = z.strictObject({
  revision: revisionRefSchema,
  previous_revision: revisionRefSchema.nullable(),
  created_at: timestamp,
  actor: z.string().nullable(),
  reason_preview: recordedReasonPreviewSchema.nullable(),
  is_current: z.boolean(),
});
export const historyPageSchema = z
  .strictObject({
    scope: z.enum(['whole_native_page', 'article', 'claim_projection', 'document', 'unavailable']),
    entries: z.array(revisionSummarySchema),
    pagination: catalogPaginationSchema,
    read_state: collectionReadStateSchema,
  })
  .refine(row => row.read_state.purpose === 'history', {
    message: 'history binding required',
    path: ['read_state'],
  });
export const changesScanSchema = z.strictObject({
  scanned_events: z.number().int().nonnegative(),
  authorized_events: z.number().int().nonnegative(),
  ledger_exhausted: z.boolean(),
  /**
   * Whether this answer moved the continuation position. A cursor token cannot
   * say: the server mints a new one for every answer, so an empty answer that
   * recorded nothing still returns a token the reader has not seen. Defaults to
   * false, so a server that cannot say is read as "not advancing" and the reader
   * stops instead of offering a control that cannot progress.
   */
  advanced: z.boolean().default(false),
  stop: z.enum([
    'authorized_library_empty',
    'ledger_exhausted',
    'no_authorized_events',
    'window_exhausted',
    'limit_reached',
    'continuation',
  ]),
});
export const recentChangeSchema = z.strictObject({
  page_key: pageKey,
  page_title: text.refine(value => Array.from(value).length <= 255).nullable(),
  authority_kind: authorityKindSchema,
  revision: revisionRefSchema,
  previous_revision: revisionRefSchema.nullable(),
  change: z.enum([
    'accepted_revision',
    'article_saved',
    'native_accepted',
    'native_edited',
    'native_revision_recorded',
    'document_revised',
  ]),
  changed_at: timestamp,
  actor: z.string().nullable(),
  reason_preview: recordedReasonPreviewSchema.nullable(),
});
export const recentChangePageSchema = z
  .strictObject({
    schema_version: z.enum(['company_brain_catalog.v1', 'company_brain_catalog.v2']),
    entries: z.array(recentChangeSchema),
    pagination: catalogPaginationSchema,
    /**
     * What this answer checked and why it stopped. A completed page with no
     * entries names why; an empty continuation page is incomplete by design and
     * keeps a cursor for a verified event still waiting to render, an event still
     * being verified, or an answer that ended during head acquisition. The reason
     * is what the reader shows instead of a dead "more remain" offer.
     */
    scan: changesScanSchema,
    read_state: collectionReadStateSchema,
    receipt: catalogReceiptSchema,
  })
  .refine(matchingCatalogVersion, { message: 'identity format mismatch' })
  .refine(row => row.read_state.purpose === 'changes', {
    message: 'changes binding required',
    path: ['read_state'],
  })
  .refine(
    row =>
      row.pagination.complete ===
      (row.scan.stop === 'authorized_library_empty' ||
        row.scan.stop === 'ledger_exhausted' ||
        row.scan.stop === 'no_authorized_events' ||
        row.scan.stop === 'window_exhausted'),
    { message: 'changes completeness/stop mismatch', path: ['scan', 'stop'] }
  );
/**
 * Whether the reader may offer to continue this changes read.
 *
 * Not `!complete` alone: an incomplete answer is only worth another click when it
 * advanced. Without this the reader could show "More remain to check" for a page
 * that returned no entries and no new position, which is a control that loops.
 */
export function changesCanContinue(page: RecentChangePage): boolean {
  return !page.pagination.complete && page.scan.advanced && !!page.pagination.next_cursor;
}
export const resolutionSchema = z.discriminatedUnion('status', [
  z
    .strictObject({
      status: z.literal('resolved'),
      page_key: pageKey,
      alias_from: z.string().nullable(),
      focus_claim: acceptedClaimSchema.nullable(),
      requested_revision: revisionRefSchema.nullable(),
      current_revision: revisionRefSchema,
      read_state: collectionReadStateSchema,
    })
    .refine(row => row.read_state.purpose === 'resolve', {
      message: 'resolve binding required',
      path: ['read_state'],
    }),
  z.strictObject({
    schema_version: z.literal('company_brain_catalog.v2').optional(),
    status: z.literal('incomplete'),
    next_cursor: token,
    scope_token: token,
  }),
]);
export type HistoryPage = z.infer<typeof historyPageSchema>;
export type RecentChangePage = z.infer<typeof recentChangePageSchema>;
export type Resolution = z.infer<typeof resolutionSchema>;
export const catalogQuerySchema = z
  .strictObject({
    q: z.string().max(200).default(''),
    classification: businessTypeSchema.nullable().default(null),
    authority: authorityKindSchema.nullable().default(null),
    filing: z.enum(['needs_home', 'filed', 'native_folder']).nullable().default(null),
    folder: text.max(100).nullable().default(null),
    limit: positive.max(100).default(50),
  })
  .refine(row => (row.filing === 'native_folder') === (row.folder !== null), {
    message: 'folder requires native_folder',
    path: ['folder'],
  });
export type CatalogQuery = z.input<typeof catalogQuerySchema>;

/** Structured library filters applied to the same complete metadata population. */
export function filterCatalogMetadata(
  entries: readonly CatalogEntry[],
  query: CatalogQuery
): CatalogEntry[] {
  return entries.filter(
    entry =>
      (!query.classification || entry.classification.type === query.classification) &&
      (!query.authority || entry.authority_kind === query.authority) &&
      (query.filing !== 'needs_home' || entry.classification.filing.state === 'needs_home') &&
      (query.filing !== 'filed' || entry.classification.filing.state === 'classified') &&
      (query.filing !== 'native_folder' ||
        (entry.authority_kind === 'native_brain' &&
          entry.classification.filing.folder === query.folder))
  );
}
