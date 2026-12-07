/**
 * Strict wire schema for the whole-library search
 * (`GET .../wiki/catalog/search/?q=`).
 *
 * The read answers from every page the reader may open, not from a loaded window, and it
 * states how it read the question (a repaired spelling, the library's own related words)
 * and how many pages it looked through. An empty `results` list with `searched.complete`
 * true is an honest "nothing in the Brain", never "nothing yet".
 */
import { z } from 'zod';

const text = z.string().min(1);
const count = z.number().int().nonnegative();

export const libraryHitSchema = z.strictObject({
  page_key: text,
  title: text,
  kind: z.enum(['native', 'entity', 'article', 'playbook', 'motion_brief']),
  type_label: text,
  quality: z.enum(['exact', 'close', 'related']),
  matched: z.array(text),
  snippet: z.string().nullable(),
  /** [start, end) character offsets into `snippet` of the words that matched. */
  highlights: z.array(z.tuple([count, count])),
  owner: text.nullable(),
  recorded_at: z.string().nullable(),
});

export const librarySearchSchema = z.strictObject({
  query: text,
  reading: z.strictObject({
    terms: z.array(text),
    /** [typed word, the word it was read as] for each repaired spelling. */
    corrected: z.array(z.tuple([text, text])),
    related: z.array(text),
  }),
  results: z.array(libraryHitSchema),
  total_matches: count,
  searched: z.strictObject({
    /**
     * The indexed populations the answer was drawn from, or `null` when the bounded count
     * attempt was cancelled. `null` is never a zero: a count that could not finish is unknown,
     * and the renderer says so instead of inventing a number.
     */
    native_pages: count.nullable(),
    entity_pages: count.nullable(),
    entity_pages_unread: count,
    /** Whether the search itself covered the library; a missing count does not change this. */
    complete: z.boolean(),
    other_pages: count.nullable(),
    /** `known` only when every population above was counted. */
    coverage: z.enum(['known', 'unknown']),
    revision: z.string().nullable().optional(),
  }),
  elapsed_ms: count,
});

export type LibraryHit = z.infer<typeof libraryHitSchema>;
export type LibrarySearch = z.infer<typeof librarySearchSchema>;
