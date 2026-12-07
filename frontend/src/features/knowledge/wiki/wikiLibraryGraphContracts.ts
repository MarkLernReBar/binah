/**
 * Strict wire schema for the whole-library graph read (`GET .../wiki/catalog/graph/`).
 *
 * It mirrors the backend `LibraryGraphPage`, `LibraryEdge`, `MentionSpan` and
 * `LibraryCoverage` exactly. A library edge is not a window-bound `Link`: it has no
 * content-window index and no context excerpt, and its source basis is the cited claim
 * or the mention's exact span in its source field. Reusing `Link` would invent those
 * fields, so this collection has its own types. The shared collection read-state purpose
 * enum stays unchanged; only this module accepts `library_graph`.
 */
import { z } from 'zod';
import {
  acceptedClaimSchema,
  pageKeySchema,
  addLinkEndpointIssues,
  catalogEntrySchema,
  catalogPaginationSchema,
  catalogReceiptSchema,
  collectionReadStateSchema,
  equalRevision,
  matchingCatalogVersion,
  revisionRefSchema,
  type RevisionRef,
} from './wikiCatalogContracts';

const text = z.string().min(1);
const pageKey = pageKeySchema;
const count = z.number().int().nonnegative();

export const mentionSpanSchema = z
  .strictObject({
    kind: z.literal('mention_span'),
    field: z.enum(['article_body', 'native_body', 'native_claim']),
    claim_id: z.uuid().nullable(),
    start: count,
    end: z.number().int(),
  })
  .superRefine((row, ctx) => {
    if ((row.claim_id !== null) !== (row.field === 'native_claim'))
      ctx.addIssue({ code: 'custom', message: 'mention claim identity mismatch' });
    if (row.end <= row.start + 3)
      ctx.addIssue({ code: 'custom', message: 'mention span cannot hold a wikilink' });
  });
export const sourceBasisSchema = z.discriminatedUnion('kind', [
  acceptedClaimSchema,
  mentionSpanSchema,
]);
export const libraryEdgeSchema = z
  .strictObject({
    origin: z.enum(['accepted_relationship', 'article_mention', 'native_mention']),
    source_page_key: pageKey,
    source_revision: revisionRefSchema,
    source_basis: sourceBasisSchema,
    target_page_key: pageKey.nullable(),
    target_revision: revisionRefSchema.nullable(),
    relationship_type: text.nullable(),
    resolution: z.enum(['resolved', 'unresolved_or_unavailable', 'ambiguous']),
    anchor_text: z.string(),
    evidence_revision_id: z.uuid().nullable(),
  })
  .superRefine((row, ctx) => {
    addLinkEndpointIssues(row, ctx);
    const basis = row.source_basis;
    const source = row.source_revision;
    const exact =
      row.origin === 'accepted_relationship'
        ? basis.kind === 'accepted_claim' &&
          source.kind === 'accepted_set' &&
          source.current_revision_ids.length === 0
        : row.origin === 'article_mention'
          ? basis.kind === 'mention_span' &&
            basis.field === 'article_body' &&
            source.kind === 'article'
          : basis.kind === 'mention_span' &&
            (basis.field === 'native_body' || basis.field === 'native_claim') &&
            (source.kind === 'native' || source.kind === 'native_unversioned');
    if (!exact) ctx.addIssue({ code: 'custom', message: 'edge source basis mismatch' });
  });
export const libraryCoverageSchema = z.strictObject({
  nodes_loaded: count,
  edges_loaded: count,
  complete: z.boolean(),
});
export const libraryGraphReadStateSchema = z.strictObject({
  ...collectionReadStateSchema.shape,
  purpose: z.literal('library_graph'),
});
export const libraryGraphPageSchema = z
  .strictObject({
    schema_version: z.enum(['company_brain_catalog.v1', 'company_brain_catalog.v2']),
    scope: z.literal('library'),
    nodes: z.array(catalogEntrySchema),
    edges: z.array(libraryEdgeSchema),
    coverage: libraryCoverageSchema,
    pagination: catalogPaginationSchema,
    read_state: libraryGraphReadStateSchema,
    receipt: catalogReceiptSchema,
  })
  .refine(matchingCatalogVersion, { message: 'identity format mismatch' })
  .superRefine((row, ctx) => {
    const issue = (message: string, path: string) =>
      ctx.addIssue({ code: 'custom', message, path: [path] });
    if (Math.max(row.nodes.length, row.edges.length) > row.pagination.limit)
      issue('library graph window exceeds its limit', 'pagination');
    const revisions = new Map<string, RevisionRef>(
      row.nodes.map(node => [node.page_key, node.revision])
    );
    if (revisions.size !== row.nodes.length) issue('duplicate library node', 'nodes');
    if (
      row.nodes.some(
        node =>
          node.authority_kind === 'derived_view' ||
          node.matched_fields.length > 0 ||
          node.excerpt !== null
      )
    )
      issue('library nodes are metadata-only catalog pages', 'nodes');
    if (row.coverage.complete !== row.pagination.complete)
      issue('coverage completeness mismatch', 'coverage');
    if (
      row.coverage.nodes_loaded < row.nodes.length ||
      row.coverage.edges_loaded < row.edges.length
    )
      issue('coverage below the returned window', 'coverage');
    for (const edge of row.edges) {
      const source = revisions.get(edge.source_page_key);
      if (source && !equalRevision(source, edge.source_revision))
        issue('edge source revision differs from its node', 'edges');
      const target =
        edge.target_page_key === null ? undefined : revisions.get(edge.target_page_key);
      if (target && (!edge.target_revision || !equalRevision(target, edge.target_revision)))
        issue('edge target revision differs from its node', 'edges');
    }
  });

export type MentionSpan = z.infer<typeof mentionSpanSchema>;
export type LibraryEdge = z.infer<typeof libraryEdgeSchema>;
export type LibraryCoverage = z.infer<typeof libraryCoverageSchema>;
export type LibraryGraphReadState = z.infer<typeof libraryGraphReadStateSchema>;
export type LibraryGraphPage = z.infer<typeof libraryGraphPageSchema>;
