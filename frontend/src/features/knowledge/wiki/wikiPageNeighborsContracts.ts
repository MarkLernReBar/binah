/**
 * Strict wire schema for the page-scoped neighbor read
 * (`GET .../wiki/catalog/graph/neighbors/?page_key=…`).
 *
 * The page-scoped companion of `graph/preview/`. A node page states counts ("Tracked
 * companies: 66"), and a count with no rows behind it is the defect this read exists to
 * close: every neighbor carries its identity (`id`, a page address that opens that page),
 * its own label, and the kind of relationship that connects it. The preview cannot answer
 * this — it walks nodes newest-first, so a page's own edges can fall entirely outside its
 * window — and the page's embedded link window verifies each edge, which is a statement
 * per member.
 *
 * `coverage.rows` is the number of rows in this payload — one per (page, relationship,
 * direction) — `coverage.relationships` the edges those rows were drawn from, and
 * `coverage.relationship_total` is present only when the cap bit. A surface therefore
 * prints a number it can enumerate, and says "showing the first N of M" when it cannot.
 */
import { z } from 'zod';
import { graphPreviewNodeSchema } from './wikiGraphPreviewContracts';

const text = z.string().min(1);
const count = z.number().int().nonnegative();

export const pageNeighborSchema = z.strictObject({
  id: text,
  kind: text,
  label: text,
  relationship: text,
  direction: z.enum(['outgoing', 'incoming']),
  /**
   * The page this row was reached through, at depth 2, and its label. A page can name a
   * population its own edges never touch — North Dakota states "Tracked companies: 66"
   * while every edge it holds is a metro — so the second hop is how those members become
   * links, and the row must say which page it came through rather than pass a company off
   * as a direct connection.
   */
  via: text.nullable(),
  via_label: text.nullable(),
});
export const pageNeighborCoverageSchema = z.strictObject({
  rows: count,
  relationships: count,
  relationship_total: count.nullable(),
  truncated: z.boolean(),
  /**
   * Which half of the adjacency this answer could enumerate. `both` is a page whose
   * connections are stored rows, so inbound and outbound are both counted; `outgoing` is a
   * page whose links live in its own text, where enumerating what names *it* would need a
   * reverse index that does not exist. Absent means `both`, so a payload written before
   * this field existed still parses and still reads the way it always did.
   */
  directions: z.enum(['both', 'outgoing']).optional(),
});
export const pageNeighborsSchema = z
  .strictObject({
    scope: z.literal('accepted'),
    depth: z.union([z.literal(1), z.literal(2)]),
    page: graphPreviewNodeSchema,
    neighbors: z.array(pageNeighborSchema),
    coverage: pageNeighborCoverageSchema,
    caps: z.strictObject({ neighbors: count }),
  })
  .superRefine((row, ctx) => {
    const issue = (message: string, path: string) =>
      ctx.addIssue({ code: 'custom', message, path: [path] });
    if (row.neighbors.length > row.caps.neighbors) issue('pages exceed the cap', 'neighbors');
    if (row.coverage.rows !== row.neighbors.length) issue('row count mismatch', 'coverage');
    // One page reached by two relationships still renders one row, so rows can never
    // exceed the edges they were drawn from.
    if (row.coverage.relationships < row.coverage.rows)
      issue('fewer relationships than rows', 'coverage');
    if (row.coverage.truncated && row.coverage.relationship_total === null)
      issue('a truncated read must state its population', 'coverage');
    // A neighbor that claims the root page is not a connection: it would render a link
    // that opens the page the reader is already on, under a count that promised members.
    if (row.neighbors.some(neighbor => neighbor.id === row.page.id))
      issue('a page is not its own neighbor', 'neighbors');
    // A first-hop answer cannot name a page it was not reached through, and a second-hop
    // row that names no page would be indistinguishable from a direct connection.
    if (row.depth === 1 && row.neighbors.some(neighbor => neighbor.via !== null))
      issue('a first-hop row has no via', 'neighbors');
    if (row.depth === 2 && row.neighbors.some(neighbor => neighbor.via && !neighbor.via_label))
      issue('a second-hop row must name the page it came through', 'neighbors');
  });

export type PageNeighbor = z.infer<typeof pageNeighborSchema>;
export type PageNeighbors = z.infer<typeof pageNeighborsSchema>;
