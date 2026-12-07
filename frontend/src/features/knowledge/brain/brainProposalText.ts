import type { BrainProposalPreview } from './brainContracts';
import { plainSourceRef } from './plainBrainText';

/**
 * The words a person reads on a Brain proposal, derived from the payload and nothing else.
 *
 * Every string here is copy the product owes its reader (`docs/brain-wiki-vocabulary.md`): no
 * snake_case key, no stored timestamp, no `revision`, no `slug`, no `unified diff` outside the
 * administrator details. The functions are pure so the review card and the queue row cannot drift
 * apart, and so each rule has one test.
 */

/** The server's placeholder for an author it could not resolve (`brain_owners.UNKNOWN_OWNER`). */
export const UNKNOWN_AUTHOR = 'Owner not recorded';

/**
 * The labels `brain_owners` itself resolves for a non-person actor. They arrive in the same
 * `author_name` / `proposed_by_name` field a person's name does, so they must be recognised before
 * that field is read as a name: a row that printed "Suggested by An automated process" would be
 * exactly the machine voice this slice removes.
 */
export const ACTOR_ROLE_NAMES: ReadonlySet<string> = new Set([
  'Aria',
  'Brain maintenance',
  'An automated process',
]);

/**
 * Markdown and wiki-link marks removed, whitespace collapsed: the same body text a reader sees,
 * as one line. Only for summaries and labels; rendering uses the reader's own parser.
 */
export function plainReaderText(text: string): string {
  return text
    .replaceAll('\r\n', '\n')
    .replace(/\[\[([^[\]]+)\]\]/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\*\*([^*]+)\*\*/g, '$1')
    .replace(/(^|[\s(])\*([^*\n]+)\*/g, '$1$2')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/^\s*[-*+]\s+/gm, '')
    .replace(/^\s*\d+[.)]\s+/gm, '')
    .replace(/^\s*>\s?/gm, '')
    .replace(/\s+/g, ' ')
    .trim();
}

/**
 * The first sentence of `text`, or the whole of it when it is one sentence. Never longer than
 * `limit` characters: a longer first sentence is cut at a word boundary and marked with an ellipsis
 * rather than silently truncated mid-word.
 */
export function oneLineSummary(text: string, limit = 140): string {
  const plain = plainReaderText(text);
  if (!plain) return '';
  const firstSentence = /^[^.!?]*[.!?]/.exec(plain)?.[0].trim() ?? plain;
  if (firstSentence.length <= limit) return firstSentence;
  const cut = firstSentence.slice(0, limit);
  const boundary = cut.lastIndexOf(' ');
  return `${(boundary > limit / 2 ? cut.slice(0, boundary) : cut).trimEnd()}…`;
}

/**
 * Machine-internal provenance: the nightly checks, the bundle's own bookkeeping, and the `word:`
 * namespace, which no backend writer emits today and which this build cannot tell a document name
 * from an id inside. Every such reference reads as "automatic check"; a reference we do know how to
 * read (a teammate's note, an Aria conversation, a nightly check) still reads through
 * `plainSourceRef`.
 */
const INTERNAL_SOURCE_REF =
  /^(?:brain_page_unlinked|brain_page_edits|brain_review|brain_links|brain_edits|dreaming|word):/;

/** A fact's source as a reader reads it: words when we have them, "automatic check" for machines. */
export function factSourceWords(sourceRef: string): string {
  const ref = sourceRef.trim();
  if (!ref) return 'not recorded';
  if (INTERNAL_SOURCE_REF.test(ref)) return 'automatic check';
  return plainSourceRef(ref);
}

/** A client slug as a product name: `acme_financial` -> `Acme Financial`. */
function clientName(slug: string): string {
  return slug
    .split(/[-_]/)
    .filter(Boolean)
    .map(part => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

export type ProposalOrigin = {
  /** `member`, `agent` or `system` — the payload's `author_kind` / `proposer.kind`. */
  kind?: string | null;
  /** `author_ref` / `proposer.actor_ref`, the raw actor key. */
  ref?: string | null;
  /** The name the server resolved, when it resolved one. */
  name?: string | null;
};

/**
 * Where a proposal came from, in words. A Brain migration's pages are not "suggested" by anyone:
 * the loader authors them under `brain-bundle:<client>:<digest>`, so the client name — data, never
 * a literal in this code — is what the reader is told.
 */
export function proposalProvenance(origin: ProposalOrigin): string {
  const ref = (origin.ref ?? '').trim();
  // The migration comes first: a bundle's author is a loader, not a person, and the client name
  // is the only thing a reader can act on.
  const bundle = /^brain-bundle:([^:]+):/.exec(ref);
  if (bundle) return `Imported with the ${clientName(bundle[1])} Brain migration`;
  // Then a person's name, because `brain_owners` resolves one and a screen showing "a teammate"
  // instead of that name is the defect this row exists to avoid. The field also carries the
  // server's own role labels, so those are filtered out before it is read as a name.
  const name = (origin.name ?? '').trim();
  const personRef = ref.startsWith('user:');
  if (name && name !== UNKNOWN_AUTHOR && (personRef || !ACTOR_ROLE_NAMES.has(name))) {
    return `Suggested by ${name}`;
  }
  // Then the actor class the ref states, then the kind, then an honest unknown.
  if (ref.startsWith('aria:') || name === 'Aria') return 'Suggested by Aria';
  if (ref.startsWith('user:') || origin.kind === 'member') return 'Suggested by a teammate';
  if (ref.startsWith('agent:') || origin.kind === 'agent' || name === 'An automated process') {
    return 'Suggested by an agent';
  }
  return 'Suggested by the system';
}

/** What accepting this proposal does, in one sentence a non-technical reader can act on. */
export function acceptSentence(preview: Pick<BrainProposalPreview, 'target' | 'proposed'>): string {
  if (preview.target.kind === 'claim')
    return `Accepting adds this fact to ${preview.proposed.title}.`;
  if (preview.target.kind === 'edit')
    return 'Accepting replaces the current version of this page with this one.';
  return 'Accepting publishes this page in your Company Brain. Readers can find it, and Binah can cite it in answers.';
}

/** The primary action's visible name: the thing being accepted, never the queue's word for it. */
export function acceptLabel(kind: BrainProposalPreview['target']['kind']): string {
  if (kind === 'claim') return 'Accept fact';
  if (kind === 'edit') return 'Accept change';
  return 'Accept page';
}

export function acceptingLabel(kind: BrainProposalPreview['target']['kind']): string {
  if (kind === 'claim') return 'Accepting fact…';
  if (kind === 'edit') return 'Accepting change…';
  return 'Accepting page…';
}

/** One run of compared text. `added` renders marked, `removed` renders struck through. */
export type ComparisonSegment = { kind: 'same' | 'added' | 'removed'; text: string };
export type ComparisonLine = {
  kind: 'same' | 'changed' | 'added' | 'removed';
  segments: ComparisonSegment[];
};

/** Beyond this many line pairs the comparison falls back to a whole-text replacement. */
const LINE_DIFF_CELL_LIMIT = 250_000;
/** Beyond this many word pairs one changed line is shown as removed-then-added. */
const WORD_DIFF_CELL_LIMIT = 40_000;

function lines(text: string): string[] {
  const all = text.replaceAll('\r\n', '\n').split('\n');
  while (all.length > 0 && all[all.length - 1]!.trim() === '') all.pop();
  return all;
}

/** Longest common subsequence index pairs, or `null` when the input is too large to compare. */
function lcs(left: string[], right: string[], cellLimit: number): Array<[number, number]> | null {
  if (left.length === 0 || right.length === 0) return [];
  if (left.length * right.length > cellLimit) return null;
  const rows = left.length + 1;
  const cols = right.length + 1;
  const table = new Uint32Array(rows * cols);
  for (let i = left.length - 1; i >= 0; i -= 1) {
    for (let j = right.length - 1; j >= 0; j -= 1) {
      table[i * cols + j] =
        left[i] === right[j]
          ? table[(i + 1) * cols + j + 1]! + 1
          : Math.max(table[(i + 1) * cols + j]!, table[i * cols + j + 1]!);
    }
  }
  const pairs: Array<[number, number]> = [];
  let i = 0;
  let j = 0;
  while (i < left.length && j < right.length) {
    if (left[i] === right[j]) {
      pairs.push([i, j]);
      i += 1;
      j += 1;
    } else if (table[(i + 1) * cols + j]! >= table[i * cols + j + 1]!) i += 1;
    else j += 1;
  }
  return pairs;
}

/** Words and the whitespace between them, so a comparison can rejoin the text unchanged. */
function words(line: string): string[] {
  return line.match(/\s+|\S+/g) ?? [];
}

function pushSegment(out: ComparisonSegment[], kind: ComparisonSegment['kind'], text: string) {
  if (!text) return;
  const last = out[out.length - 1];
  if (last && last.kind === kind) last.text += text;
  else out.push({ kind, text });
}

/** One changed line compared word by word; unchanged lines around it stay whole. */
function changedLine(base: string, proposed: string): ComparisonLine {
  const left = words(base);
  const right = words(proposed);
  const pairs = lcs(left, right, WORD_DIFF_CELL_LIMIT);
  if (!pairs) {
    return {
      kind: 'changed',
      segments: [
        { kind: 'removed', text: base },
        { kind: 'added', text: proposed },
      ],
    };
  }
  const segments: ComparisonSegment[] = [];
  let i = 0;
  let j = 0;
  for (const [li, ri] of pairs) {
    while (i < li) pushSegment(segments, 'removed', left[i++]!);
    while (j < ri) pushSegment(segments, 'added', right[j++]!);
    pushSegment(segments, 'same', left[li]!);
    i = li + 1;
    j = ri + 1;
  }
  while (i < left.length) pushSegment(segments, 'removed', left[i++]!);
  while (j < right.length) pushSegment(segments, 'added', right[j++]!);
  return { kind: 'changed', segments };
}

/**
 * A body change as lines a person can read: unchanged lines whole, a changed line compared word by
 * word, and a size cap that degrades to "removed, then added" rather than inventing a match.
 */
export function comparisonLines(base: string, proposed: string): ComparisonLine[] {
  const left = lines(base);
  const right = lines(proposed);
  const pairs = lcs(left, right, LINE_DIFF_CELL_LIMIT);
  if (!pairs) {
    return [
      ...left.map(line => ({
        kind: 'removed' as const,
        segments: [{ kind: 'removed' as const, text: line }],
      })),
      ...right.map(line => ({
        kind: 'added' as const,
        segments: [{ kind: 'added' as const, text: line }],
      })),
    ];
  }
  const out: ComparisonLine[] = [];
  let i = 0;
  let j = 0;
  const flushRun = (baseRun: string[], proposedRun: string[]) => {
    const shared = Math.min(baseRun.length, proposedRun.length);
    for (let position = 0; position < shared; position += 1) {
      out.push(changedLine(baseRun[position]!, proposedRun[position]!));
    }
    for (const line of baseRun.slice(shared))
      out.push({ kind: 'removed', segments: [{ kind: 'removed', text: line }] });
    for (const line of proposedRun.slice(shared))
      out.push({ kind: 'added', segments: [{ kind: 'added', text: line }] });
  };
  for (const [li, ri] of pairs) {
    if (li > i || ri > j) flushRun(left.slice(i, li), right.slice(j, ri));
    out.push({ kind: 'same', segments: [{ kind: 'same', text: left[li]! }] });
    i = li + 1;
    j = ri + 1;
  }
  if (i < left.length || j < right.length) flushRun(left.slice(i), right.slice(j));
  return out;
}

/** The body change as one sentence, for the case where the words themselves did not change. */
export function bodyComparisonNote(base: string, proposed: string): string | null {
  if (base === proposed) return 'The text is unchanged.';
  if (base.replaceAll('\r\n', '\n') === proposed.replaceAll('\r\n', '\n'))
    return 'Only the line endings changed.';
  if (base.trimEnd() === proposed.trimEnd()) return 'Only trailing whitespace changed.';
  return null;
}

/** The title change as a sentence: "yes/no", in the reader's words. */
export function titleChangeSentence(baseTitle: string, proposedTitle: string): string {
  if (baseTitle === proposedTitle) return 'The title is unchanged.';
  return `The title changes from “${baseTitle}” to “${proposedTitle}”.`;
}
