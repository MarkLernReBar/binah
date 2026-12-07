/** Typed contracts for the Company Brain routes (`backend/organization_knowledge/brain_urls.py`). */

export type UUID = string;
/**
 * Every `page_type` the server may send: the typed knowledge keys plus the legacy
 * navigation keys (`segment` is both), 37 in all, in the server's own order.
 *
 * `BRAIN_PAGE_TYPES` / `BRAIN_PAGE_TYPE_KEYS` in
 * `backend/organization_knowledge/models.py` are the authority, not this file. This list
 * must match them key for key: `brainPreviewParser.test.ts` reads that module and fails
 * when the two vocabularies drift. It replaces a legacy-only set that rejected every
 * typed page as `page_type is invalid`, which made typed pages unopenable and
 * unconfirmable in Manage > Review.
 */
export const BRAIN_PAGE_TYPE_KEYS = [
  'company-description',
  'org-hierarchy',
  'user',
  'product',
  'pricing',
  'icp',
  'persona',
  'segment',
  'competitor',
  'customer-proof',
  'positioning',
  'messaging',
  'battle-card',
  'objection',
  'voice-and-rules',
  'glossary',
  'gtm-motion',
  'talk-track',
  'sequence-pattern',
  'decision',
  'preference',
  'open-question',
  'conflict',
  'outcome',
  'goal-metric',
  'buying-signal',
  'guardrail',
  'tech-stack',
  'index',
  'company',
  'account',
  'person',
  'concept',
  'fact',
  'play',
  'source',
  'agent',
] as const;
/** Derived from the list, so the union and the runtime check cannot drift apart. */
export type BrainPageType = (typeof BRAIN_PAGE_TYPE_KEYS)[number];
/** The membership check every Brain parse site uses for a `page_type`. */
export const BRAIN_PAGE_TYPE_SET: ReadonlySet<BrainPageType> = new Set(BRAIN_PAGE_TYPE_KEYS);
export type BrainConfidence = '' | 'high' | 'medium' | 'low';
export type BrainAuthorKind = 'agent' | 'member' | 'system';

/** The older fact a new proposal says it replaces. */
export type BrainReplacesNote = {
  claim_id: string;
  text: string;
  page_title: string;
  observed_at: string;
};

export type BrainQueueClaim = {
  claim_id: string;
  text: string;
  source_ref: string;
  replaces?: BrainReplacesNote | null;
};

export type BrainQueuePage = {
  page_id: string;
  slug: string;
  title: string;
  /**
   * One plain line about the proposed page, composed by the server from its body. Absent
   * from a backend that predates it and `''` for a page with an empty body.
   */
  summary?: string;
  page_type: string;
  author_kind: string;
  author_ref: string;
  /** The proposer's name, resolved on the server. Absent from older responses. */
  author_name?: string;
  claims: BrainQueueClaim[];
};

export type BrainQueueClaimProposal = {
  claim_id: string;
  page_slug: string;
  text: string;
  source_ref: string;
  replaces?: BrainReplacesNote | null;
};

export type BrainQueueEdit = {
  edit_id: string;
  page_id: string;
  page_slug: string;
  title: string;
  reason: string;
  proposed_by: string;
  proposed_by_name?: string;
  base_version: number;
};

/** The seven filing groups the review queue can narrow to, in the order it lists them. */
export type BrainQueueGroup =
  | 'company'
  | 'market'
  | 'story'
  | 'motion'
  | 'memory'
  | 'support'
  | 'other';

/** Pending PAGE counts per filing group, computed before any filter is applied. */
export type BrainQueueFacets = Record<BrainQueueGroup, number>;

/** The server-side narrowing of the queue; every field is optional. */
export type BrainQueueQuery = {
  q?: string;
  group?: BrainQueueGroup | '';
  page_type?: string;
};

export type BrainQueue = {
  pages: BrainQueuePage[];
  claims: BrainQueueClaimProposal[];
  edits: BrainQueueEdit[];
  /** Pending rows of every kind before the cap and before any filter. */
  total: number;
  /** True when the 200-per-list cap withheld rows that match this request. */
  truncated: boolean;
  facets: BrainQueueFacets;
};

/** A queue selection. Its disjoint kind prevents claim/edit/page fields from being combined. */
export type BrainProposalSelection =
  | { kind: 'page'; page_id: UUID; with_claims: boolean }
  | { kind: 'claim'; page_slug: string; claim_id: UUID }
  | { kind: 'edit'; page_id: UUID; edit_id: UUID };

export type BrainDismissDecision =
  | { decision: 'dismiss'; reason: string; page_id: UUID }
  | { decision: 'dismiss'; reason: string; page_slug: string; claim_id: UUID }
  | { decision: 'dismiss'; reason: string; page_id: UUID; edit_id: UUID };

export type BrainClaimSnapshot = {
  claim_id: UUID;
  text: string;
  source_ref: string;
  observed_at: string;
  confidence: BrainConfidence;
};

export type BrainSourceJson =
  | null
  | boolean
  | number
  | string
  | BrainSourceJson[]
  | { [key: string]: BrainSourceJson };

export type BrainSourceState = {
  as_of: string;
  source_refs: Array<string | { [key: string]: BrainSourceJson }> | null;
  confidence: '' | 'human-stated' | 'agent-inferred' | 'unverified';
  last_verified: string | null;
  review_ttl: number | null;
};

export type BrainPageSnapshot = {
  source_state?: BrainSourceState | null;
  business_metadata?: BusinessMetadata | null;
  page_type: BrainPageType;
  title: string;
  body: string;
  as_of: string;
  claims: BrainClaimSnapshot[];
};

export type BrainPreviewTarget =
  | {
      kind: 'page';
      page_id: UUID;
      page_slug: string;
      proposal_id: UUID;
      with_claims: boolean;
    }
  | {
      kind: 'claim';
      page_id: UUID;
      page_slug: string;
      proposal_id: UUID;
      with_claims: null;
    }
  | {
      kind: 'edit';
      page_id: UUID;
      page_slug: string;
      proposal_id: UUID;
      with_claims: null;
    };

export type BrainPreviewBase =
  | { kind: 'absent'; version: 0; revision_id: null; content: null }
  | { kind: 'revision'; version: number; revision_id: UUID; content: BrainPageSnapshot };

export type BrainProposalPreview = {
  schema_version: 'brain-proposal-preview.v1' | 'brain-proposal-preview.v2';
  complete: true;
  target: BrainPreviewTarget;
  proposer: { actor_ref: string | null; kind: BrainAuthorKind | null; proposed_at: string };
  reason: string | null;
  base: BrainPreviewBase;
  proposed: BrainPageSnapshot;
  deferred_claims: BrainClaimSnapshot[];
  diff: {
    title_changed: boolean;
    body_changed: boolean;
    title_unified: string;
    body_unified: string;
    claims_added: UUID[];
    claims_removed: UUID[];
  };
  preview_token: string;
};

/** Readback correlation deliberately cannot be submitted as an acceptance token. */
export type BrainReviewedSnapshot = Pick<BrainProposalPreview, 'target' | 'base' | 'proposed'>;

export type BrainAcceptDecision = {
  decision: 'accept';
  page_id: UUID;
  claim_id?: UUID;
  edit_id?: UUID;
  with_claims?: boolean;
  preview_token: string;
  base_version: number;
};

export type BrainAcceptResult = {
  decision: 'accept';
  page_id: UUID;
  revision_version: number;
  accepted_claims: UUID[];
  edit_id?: UUID;
};

export type BrainDismissResult = {
  decision: 'dismiss';
  page_id: UUID;
  claim_id: UUID | null;
  edit_id?: UUID;
};

export type BrainEpistemicStatus =
  | 'verified'
  | 'supported'
  | 'learning'
  | 'contested'
  | 'debunked';

export type BrainKnowledgePurpose =
  | 'resource_routing'
  | 'copy_and_voice_rule'
  | 'domain_interpretation'
  | 'operational_metric';

export type BrainPageSummary = {
  business_metadata?: BusinessMetadata | null;
  id: string;
  slug: string;
  title: string;
  page_type: string;
  body: string;
  as_of: string;
  epistemic_status?: BrainEpistemicStatus;
  agent_rule?: string;
  purpose?: BrainKnowledgePurpose;
  canonical_question?: string;
  state_key?: string;
  importance_weight?: number;
  retrieval_count_30d?: number;
  daily_sparkline_30d?: number[];
};

export type BrainAcceptedPage = BrainPageSummary & {
  category?: BrainKnowledgeCategory;
  claims: Array<BrainClaimSnapshot & { revision_id: UUID | null; revision_version: number | null }>;
};

export type BrainAcceptedProposal = { kind: 'page' | 'claim' | 'edit'; proposal_id: UUID };

export type BrainRevision = BrainPageSnapshot & {
  accepted_proposals: BrainAcceptedProposal[];
  revision_id: string;
  reason: string;
  version: number;
  title: string;
  body: string;
  accepted_by: string;
  accepted_at: string;
};

export type BrainRestoreResult = { page_id: string; revision_version: number };

export type BusinessMetadata = {
  schema_version: 1;
  type: 'voice-and-rules';
  owner: string;
  sources: string[];
  confidence: 'human-stated' | 'agent-inferred' | 'unverified';
  last_verified: string | null;
  review_ttl: number | null;
  visibility: 'org';
  supersedes: null;
};
export type CuratedPageInput = { title: string; body: string; business_metadata: BusinessMetadata };

/** Guided Add Knowledge categories. The server maps each to a page type and folder. */
export type BrainKnowledgeCategory =
  | 'company'
  | 'products'
  | 'customers-and-icp'
  | 'messaging-and-voice'
  | 'objections-and-competitors'
  | 'playbooks'
  | 'client-or-workspace';

export type BrainKnowledgePlacement = {
  category: BrainKnowledgeCategory;
  folder: string;
  page_type: BrainPageType;
};

export type BrainOwner = { ref: string; name: string };

export type BrainKnowledgeProposal = {
  page_id: UUID;
  slug: string;
  status: 'proposed';
  placement: BrainKnowledgePlacement;
  owner: BrainOwner | null;
  /** The older fact this proposal says it replaces, until an admin decides. */
  replaces: { replaces_claim_id: string; replaces_text: string } | null;
};

/** A personal preference is written to the person's private notepad, never the shared Brain. */
export type BrainPersonalNote = { scope: 'personal'; title: string; owner: BrainOwner | null };

export type BrainKnowledgeResult =
  | ({ scope: 'shared' } & BrainKnowledgeProposal)
  | BrainPersonalNote;

export type KnowledgeSourceMode = 'paste' | 'file' | 'transcript' | 'page';

export type BrainKnowledgeSource = {
  kind: KnowledgeSourceMode;
  text: string;
  source_ref: string;
  observed_on: string;
  title_hint: string;
  original_chars: number;
  truncated: boolean;
  notes: string[];
};

export type BrainCategoryDecision = {
  status: 'suggested' | 'review' | 'unavailable';
  choice: string | null;
  probability: number | null;
  model: string | null;
  skip_reason: string;
};

export type BrainKnowledgeSuggestion = {
  category_decision?: BrainCategoryDecision | null;
  statement_source?: 'workspace_model' | 'source_sentence';
  category: BrainKnowledgeCategory;
  category_label: string;
  folder: string;
  title: string;
  statement: string;
  scope: 'shared' | 'personal';
  scope_reason: string;
  ambiguous: boolean;
  confidence: 'high' | 'medium' | 'low';
  reason: string;
  engine: 'aria' | 'keywords';
  fallback_reason: string;
  replaces: string[];
};

export type BrainRelatedFact = {
  claim_id: string;
  page_slug: string;
  page_title: string;
  text: string;
  observed_at: string;
  source_ref: string;
  relation: 'duplicate' | 'may_contradict' | 'related';
  status: string;
};

export type BrainKnowledgePrepared = {
  source: BrainKnowledgeSource;
  suggestion: BrainKnowledgeSuggestion;
  placement: BrainKnowledgePlacement & { label: string };
  related: BrainRelatedFact[];
  owner: BrainOwner;
};

export type BrainRetirement = {
  claim_id: string;
  text: string;
  source_ref: string;
  observed_at: string;
  page_slug: string;
  page_title: string;
  can_retire: boolean;
  replacement: {
    claim_id: string;
    text: string;
    status: string;
    source_ref: string;
    observed_at: string;
    page_slug: string;
    page_title: string;
    author_name: string;
  };
};

export type BrainDreamingObservation = {
  observation_id: string;
  observation_type: string;
  surface: string;
  status: string;
  statement: string;
  action: string;
  claims_added: number;
  source_read_ids: string[];
  suppression_reasons: string[];
  slug: string | null;
};

export type BrainDreamingClaim = {
  text: string;
  source_ref: string;
  observed_at: string;
  status: string;
};

export type BrainDreamingProposal = {
  slug: string;
  title: string;
  status: string;
  claims: BrainDreamingClaim[];
};

export type BrainDreamingPageRef = { slug: string; title: string; page_id: string | null };

/** One thing the night did to the Brain, in plain words, with its pages and its decision. */
export type BrainDreamingChange = {
  kind: 'link' | 'phrasing' | 'conflict' | 'stale' | string;
  why: string;
  note: string;
  action: string;
  /** waiting, accepted, dismissed, or why nothing was proposed. Read live, not from the receipt. */
  decision: string;
  /** The page changed first, then the pages it relates to. */
  pages: BrainDreamingPageRef[];
};

export type BrainCounts = { pages: number; links: number; orphan_pages: number };

export type BrainDreamingBrain = {
  before: BrainCounts;
  after: BrainCounts;
  links_written: number;
  found: { unlinked_pages: number; conflicts: number; stale: number };
  model_turns: number;
  phrasing: { status: string; reason?: string; pages_asked?: number };
};

export type BrainDreamingReport = {
  /** Null only when no night ran inside the checked window. */
  night: string | null;
  status: 'completed' | 'disabled' | 'not_run' | string;
  observations: BrainDreamingObservation[];
  proposals: BrainDreamingProposal[];
  /** Empty for a night recorded before Brain tending existed. */
  changes: BrainDreamingChange[];
  brain: BrainDreamingBrain | null;
  checked_nights: string[];
};

export type BrainCorePackCandidate = {
  page_id: string;
  slug: string;
  title: string;
  page_type: string;
  always_on: boolean;
  tokens: number;
};

export type BrainCorePackPage = {
  page_id: string;
  slug: string;
  page_type: string;
  title: string;
  body: string;
  visibility: string;
  as_of: string;
  revision_ref: string;
};

export type BrainCorePackStatus = {
  digest: string;
  pages: BrainCorePackPage[];
  token_count: number;
  cap: number;
  cap_source: string;
  empty_reason: string;
  drafts_enabled: boolean;
  publish_on_accept_enabled: boolean;
  eligible_candidates: BrainCorePackCandidate[];
};

export type BrainAlwaysOnToggleResult = {
  page_id: string;
  slug: string;
  page_type: string;
  always_on: boolean;
  replaced_slug: string | null;
  core_token_count: number;
  core_token_cap: number;
};

export type BrainVerifyPageResult = {
  page_id: string;
  slug: string;
  last_verified: string;
  review_ttl: number;
  confidence: string;
  revision_version: number;
};

export type BrainApplyTendingLinksResult = {
  accepted_count: number;
  accepted_slugs: string[];
  skipped_held_count: number;
  skipped_stale_count: number;
};

