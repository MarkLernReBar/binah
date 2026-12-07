import type { BrainPageType } from './brainContracts';

/**
 * What each Brain page type is called, and the group it files under.
 *
 * `BRAIN_PAGE_TYPES` (`backend/organization_knowledge/models.py`) is the label authority and
 * `PAGE_CATALOG` (`backend/organization_knowledge/business_pages.py`) is the group authority; this
 * module mirrors both, and `brainPageTypes.test.ts` parses the two backend modules and fails when
 * they drift — the same guard `brainPreviewParser.test.ts` already keeps on the type-key set. The
 * reader prints these strings character for character (`docs/brain-wiki-vocabulary.md`: `ICP`,
 * `Talk Track`, `Voice and Rules`), so a local paraphrase would be a copy defect, not a style
 * choice.
 */
export const BRAIN_TYPE_LABELS: Record<BrainPageType, string> = {
  'company-description': 'Company Description',
  'org-hierarchy': 'Org Hierarchy',
  user: 'User',
  product: 'Product',
  pricing: 'Pricing',
  icp: 'ICP',
  persona: 'Persona',
  segment: 'Segment',
  competitor: 'Competitor',
  'customer-proof': 'Customer Proof',
  positioning: 'Positioning',
  messaging: 'Messaging',
  'battle-card': 'Battle Card',
  objection: 'Objection',
  'voice-and-rules': 'Voice and Rules',
  glossary: 'Glossary',
  'gtm-motion': 'GTM Motion',
  'talk-track': 'Talk Track',
  'sequence-pattern': 'Sequence Pattern',
  decision: 'Decision',
  preference: 'Preference',
  'open-question': 'Open Question',
  conflict: 'Conflict',
  outcome: 'Outcome',
  'goal-metric': 'Goal Metric',
  'buying-signal': 'Buying Signal',
  guardrail: 'Guardrail',
  'tech-stack': 'Tech Stack',
  index: 'Index',
  company: 'Company',
  account: 'Account',
  person: 'Person',
  concept: 'Concept',
  fact: 'Fact',
  play: 'Play',
  source: 'Source',
  agent: 'Agent',
};

/** The six filing groups, in the reading order the library uses (`BRAIN_GROUP_KINDS`). */
export type BrainGroupKey = 'company' | 'market' | 'story' | 'motion' | 'memory' | 'support';

export const BRAIN_GROUP_LABELS: Record<BrainGroupKey, string> = {
  company: 'Company',
  market: 'Market',
  story: 'Story',
  motion: 'Motion',
  memory: 'Memory',
  support: 'Support',
};

/**
 * The group of every page type that has one. Ten of the 37 keys have none — `index`, `outcome` and
 * the eight provider-facing kinds (`person`, `fact`, `account`, `company`, `concept`, `play`,
 * `source`, `agent`) — and `null` is the answer for them: a read that invented a group would file
 * a page where nobody put it.
 */
export const BRAIN_TYPE_GROUPS: Partial<Record<BrainPageType, BrainGroupKey>> = {
  'company-description': 'company',
  'org-hierarchy': 'company',
  user: 'company',
  product: 'company',
  pricing: 'company',
  icp: 'market',
  persona: 'market',
  segment: 'market',
  competitor: 'market',
  'customer-proof': 'market',
  positioning: 'story',
  messaging: 'story',
  'battle-card': 'story',
  objection: 'story',
  'voice-and-rules': 'story',
  glossary: 'story',
  'gtm-motion': 'motion',
  'talk-track': 'motion',
  'sequence-pattern': 'motion',
  decision: 'memory',
  preference: 'memory',
  'open-question': 'support',
  conflict: 'support',
  'goal-metric': 'support',
  'buying-signal': 'support',
  guardrail: 'support',
  'tech-stack': 'support',
};

function knownType(pageType: string | null | undefined): BrainPageType | null {
  const key = typeof pageType === 'string' ? pageType.trim() : '';
  return Object.hasOwn(BRAIN_TYPE_LABELS, key) ? (key as BrainPageType) : null;
}

/**
 * The reader's name for a page type, or `null` for a key this build does not know. A newer server
 * can send one; the queue then shows no type chip rather than a raw wire key, because a
 * snake_case key on screen is worse than a missing chip.
 */
export function brainTypeLabel(pageType: string | null | undefined): string | null {
  const key = knownType(pageType);
  return key ? BRAIN_TYPE_LABELS[key] : null;
}

/** The filing group of a page type, or `null` for an untyped page. */
export function brainTypeGroup(pageType: string | null | undefined): BrainGroupKey | null {
  const key = knownType(pageType);
  return key ? (BRAIN_TYPE_GROUPS[key] ?? null) : null;
}

/** The reader's word for a filing group. */
export function brainGroupLabel(group: BrainGroupKey): string {
  return BRAIN_GROUP_LABELS[group];
}
