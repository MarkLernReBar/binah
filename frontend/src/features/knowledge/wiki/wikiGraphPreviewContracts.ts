/**
 * Strict wire schema for the bounded aggregate graph read
 * (`GET .../wiki/catalog/graph/preview/`).
 *
 * This is the annex's W1 payload: labels and adjacency only. A preview node carries a
 * subject key, its group and its title -- no revision, no claim, no body. That is what
 * lets the canvas paint from one bounded response instead of walking the library, and it
 * is why this schema is deliberately smaller than `LibraryGraphPage`: a preview is not a
 * validated walk window and must never be read as one.
 *
 * The optional additions are the opt-in `fold=bulk` response: a folded population arrives
 * as one `groups` entry with its true count instead of its members, an aggregated edge may
 * state how many rows it stands for, and coverage may state how many pages the groups
 * stand for. Absent, every shape here is byte-identical to the unfolded payload, so a
 * backend that predates folding keeps parsing exactly as it did.
 */
import { z } from 'zod';
import { brainGroupSchema } from './wikiCatalogContracts';

const text = z.string().min(1);
const count = z.number().int().nonnegative();
const population = z.number().int().positive();

export const graphPreviewNodeSchema = z.strictObject({
  id: text,
  kind: text,
  label: text,
  /** Names of the accepted, current roles; absent for a non-native node. */
  roles: z.array(text).optional(),
  /**
   * The filing group of the page type this node carries. `kind` stays the raw page type
   * (`icp`), so a reader can still see the type; absent for a page with no page type, which
   * keeps the kind grouping it has always had.
   */
  group: brainGroupSchema.optional(),
});
/**
 * One folded population: the pages the canvas draws as one node. `id` is the address the
 * edges use, `count` is the population's true size, and `store` says which store the pages
 * live in so a native page type and a projection kind of the same spelling stay distinct.
 */
export const graphPreviewGroupSchema = z.strictObject({
  id: text,
  store: z.enum(['projection', 'native']),
  kind: text,
  count: population,
  /** The six-group filing key when the kind is a typed native page type. */
  page_group: brainGroupSchema.optional(),
});
export const graphPreviewEdgeSchema = z.strictObject({
  src: text,
  dst: text,
  kind: text,
  /** An accepted core predicate such as competes_with; absent for a plain mention. */
  predicate: text.optional(),
  /** Rows this aggregated edge stands for; absent means one row. */
  weight: population.optional(),
});
export const graphPreviewCapsSchema = z.strictObject({
  nodes: count,
  edges: count,
});
export const graphPreviewCoverageSchema = z.strictObject({
  node_count: count,
  edge_count: count,
  node_total: count.nullable(),
  edge_total: count.nullable(),
  /** Pages represented by `groups` rather than drawn individually. */
  grouped_count: count.optional(),
  truncated: z.boolean(),
});
export const graphPreviewSchema = z
  .strictObject({
    scope: z.literal('accepted'),
    nodes: z.array(graphPreviewNodeSchema),
    edges: z.array(graphPreviewEdgeSchema),
    /** Folded populations; omitted when nothing is folded. */
    groups: z.array(graphPreviewGroupSchema).optional(),
    caps: graphPreviewCapsSchema,
    coverage: graphPreviewCoverageSchema,
  })
  .superRefine((row, ctx) => {
    const issue = (message: string, path: string) =>
      ctx.addIssue({ code: 'custom', message, path: [path] });
    if (row.nodes.length > row.caps.nodes) issue('preview exceeds its node cap', 'nodes');
    if (row.edges.length > row.caps.edges) issue('preview exceeds its edge cap', 'edges');
    if (row.coverage.node_count !== row.nodes.length) issue('node count mismatch', 'coverage');
    if (row.coverage.edge_count !== row.edges.length) issue('edge count mismatch', 'coverage');
    const ids = new Set(row.nodes.map(node => node.id));
    if (ids.size !== row.nodes.length) issue('duplicate preview node', 'nodes');
    const groups = row.groups ?? [];
    const groupIds = new Set(groups.map(group => group.id));
    if (groupIds.size !== groups.length) issue('duplicate preview group', 'groups');
    for (const group of groups) {
      if (ids.has(group.id)) issue('group id collides with a node id', 'groups');
    }
    // A group's count is a population, so a payload that folds nothing must not carry one.
    if (row.coverage.grouped_count !== undefined) {
      const total = groups.reduce((sum, group) => sum + group.count, 0);
      if (row.coverage.grouped_count !== total)
        issue('grouped count does not match its groups', 'coverage');
    }
    const addresses = new Set([...ids, ...groupIds]);
    for (const edge of row.edges) {
      if (!addresses.has(edge.src) || !addresses.has(edge.dst))
        issue('dangling preview edge', 'edges');
    }
  });

export type GraphPreviewNode = z.infer<typeof graphPreviewNodeSchema>;
export type GraphPreviewGroup = z.infer<typeof graphPreviewGroupSchema>;
export type GraphPreviewEdge = z.infer<typeof graphPreviewEdgeSchema>;
export type GraphPreviewCaps = z.infer<typeof graphPreviewCapsSchema>;
export type GraphPreviewCoverage = z.infer<typeof graphPreviewCoverageSchema>;
export type GraphPreview = z.infer<typeof graphPreviewSchema>;
