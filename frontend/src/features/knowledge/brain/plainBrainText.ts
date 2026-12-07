/**
 * The review queue shows text the nightly checks and Aria wrote for a reader. These
 * helpers turn the machine parts of that text (source references, internal table names,
 * page slugs) into plain words. They only change what is displayed; stored text and the
 * decision payloads are untouched.
 */

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function shortDate(iso: string): string | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (!match) return null;
  const month = MONTHS[Number(match[2]) - 1];
  return month ? `${month} ${Number(match[3])}` : null;
}

const SURFACE_LABELS: Record<string, string> = {
  brain_links: 'the Brain’s links',
  brain_edits: 'Brain edits',
  brain_review: 'Brain review',
};

/** A source reference as a short phrase a reader can use. Unknown shapes pass through. */
export function plainSourceRef(ref: string): string {
  const aria = /^aria-chat:[^:]*:[^:]*:(\d{4}-\d{2}-\d{2}):(.*)$/.exec(ref);
  if (aria) {
    const date = shortDate(aria[1]);
    const note = aria[2].trim();
    return [date ? `Aria conversation, ${date}` : 'Aria conversation', note]
      .filter(Boolean)
      .join(' · ');
  }
  const added = /^add-knowledge:[^:]+:[^:]+:(\d{4}-\d{2}-\d{2})$/.exec(ref);
  if (added) {
    const date = shortDate(added[1]);
    return date ? `Added by a teammate, ${date}` : 'Added by a teammate';
  }
  const nightly = /^dreaming:[^:]+:[^:]+:(\d{4}-\d{2}-\d{2})/.exec(ref);
  if (nightly) {
    const date = shortDate(nightly[1]);
    return date ? `Nightly check, ${date}` : 'Nightly check';
  }
  if (/^brain_page_unlinked:/.test(ref)) return 'Nightly check of page links';
  if (/^brain_page_edits:/.test(ref)) return 'Nightly check of page edits';
  return ref;
}

/** A proposal title without the internal surface name ("… in brain_links"). */
export function plainProposalTitle(title: string): string {
  return title.replace(
    / in (brain_links|brain_edits|brain_review)$/,
    (_all, surface: string) => ` in ${SURFACE_LABELS[surface] ?? surface}`
  );
}

/** Claim text without page slugs or the "Computed from: …" list of machine references. */
export function plainClaimText(text: string): string {
  return text
    .replace(/Accepted page [\w-]+ \(([^)]+)\)/g, 'The page “$1”')
    .replace(/\s*Computed from:[^]*$/, '')
    .trim();
}
