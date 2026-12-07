/**
 * Wire contracts for the governed knowledge wiki (slice 2.3).
 *
 * Every type mirrors the Python serialization verbatim — snake_case field
 * names, nullable shapes, and the discriminated `origin` on backlinks — so the
 * adapter translates nothing it does not own. Backend source of truth:
 * `backend/organization_knowledge/wiki.py`.
 *
 * Two kind unions, kept apart because the serializations differ. Subject
 * summaries (`_subject_summary`) emit graph node kinds; wiki pages (`wiki_page`)
 * emit six page kinds including `cluster`, which never appears on a summary.
 *
 * `wiki_article` is the sixth kind (living-wiki UX slice): a freeform markdown
 * page with `title`, `body`, and server-resolved `links`. It widens both unions
 * because a saved article is a page and may appear as an index subject. Any
 * further kind must be widened here AND in the tolerant reader
 * (`parseWikiPagePayload` in wikiAdapter.ts) — that parse is the seam for
 * slices 2/3; never cast an unknown envelope into an existing variant.
 */

/** Node kinds as `_subject_summary` emits them (`KnowledgeGraphNode.NodeKind`). */
export type WikiNodeKind = 'concept' | 'entity' | 'playbook' | 'motion_brief' | 'wiki_article';

/** Page kinds as `wiki_page` emits them (the six-kind dispatch). */
export type WikiPageKind = 'entity' | 'concept' | 'cluster' | 'playbook' | 'motion_brief' | 'wiki_article';

export type WikiReceipt = {
  receipt_id?: string;
  request_id?: string;
};

export type WikiPagination = {
  offset: number;
  limit: number;
  has_more: boolean;
};

/** One node of the graph snapshot: `_subject_summary` in wiki.py. */
export type WikiSubjectSummary = {
  node_id: string;
  kind: WikiNodeKind;
  subject_key: string;
  /**
   * Canonical human URL slug (wiki-subject-slugs.v1; docs/contracts/
   * organization-knowledge/wiki-subject-slugs.md). Optional on the type so
   * payloads that predate the emit list still parse; when present it is the
   * ONLY URL/display identity — `subject_key` stays internal wire.
   */
  subject_slug?: string;
  display_name: string;
  cluster: string;
  claim_count: number;
};

export type WikiCitation = {
  source_type: string;
  locator: string;
  as_of: string | null;
};

export type WikiClaimRow = {
  revision_id: string;
  claim_type: string;
  epistemic_class: string;
  as_of: string;
  claim_text: string;
  citation: WikiCitation;
};

export type WikiConceptClaimRow = WikiClaimRow & {
  /** Only present on concept pages: the owning entity subject key. */
  subject: string;
  /** Owning entity's canonical URL slug (wiki-subject-slugs.v1). */
  subject_slug?: string;
};

export type WikiRelationshipRow = {
  relationship_type: string;
  evidence_revision_id: string | null;
  other_display_name: string;
};

/**
 * Claim-page freshness, exactly as entity/concept/cluster pages emit it
 * (`_entity_page`/`_concept_page`/`_cluster_page` in wiki.py).
 */
export type WikiClaimFreshness = {
  oldest_claim_as_of: string | null;
  newest_claim_as_of: string | null;
  stale_claim_types: string[];
};

/**
 * Document-page freshness, exactly as `_binding_freshness` emits it for
 * playbook and motion_brief pages (wiki.py) — source bindings, not claims.
 */
export type WikiBindingFreshness = {
  oldest_source_as_of: string | null;
  newest_source_as_of: string | null;
  stale_slot_keys: string[];
  stale_banner: boolean;
};

export type WikiInvalidationRow = {
  revision_id: string;
  reason: string;
  invalidated_at: string;
};

/** Identity blocks as the page serializers emit them: one shape per kind. */
export type WikiEntityIdentity = {
  display_name: string;
  object_type: string;
  subject_ref: string;
};

export type WikiConceptIdentity = {
  display_name: string;
  claim_type: string;
};

export type WikiClusterIdentity = {
  display_name: string;
  object_type: string;
};

export type WikiPlaybookIdentity = {
  display_name: string;
  slug: string;
  motion_type: string;
  status: string;
  revision: number;
};

export type WikiMotionBriefIdentity = {
  display_name: string;
  brief_ref: string;
  revision: number;
  created_by: string | null;
};

export type WikiPlaybookSlotRow = {
  key: string;
  slot_type: string;
  required: boolean;
  default_rule: string | null;
  human_description: string;
};

export type WikiPlaybookBindingRow = {
  slot_key: string;
  source_ref: string;
  selector: string;
  freshness_min: string | null;
  citation: WikiCitation;
};

export type WikiUsedByBriefRow = {
  brief_ref: string;
  /** Canonical URL slug for `motion_brief:<brief_ref>` (wiki-subject-slugs.v1). */
  subject_slug?: string;
  display_name: string;
  revision: number;
  playbook_revision_ref: number;
};

export type WikiChainStage = {
  name: string;
  trigger: string;
  sequence_ref: string | null;
  sequence_spec: Readonly<Record<string, unknown>> | null;
  exit: string | null;
  wait_window: string | null;
};

export type WikiMotionBriefPlaybookRef = {
  subject_key: string;
  subject_slug?: string;
  slug: string;
  title: string;
  revision: number;
};

/**
 * Resolved slot fills on a motion brief: `{slot_key: string | string[] | null}`
 * — the pinned ResolvedSlotValue shape validated at the brief write boundary
 * (`_validate_brief_bindings_resolved`, backend/sequences/serializers.py) and
 * produced by `resolve_playbook_slots._coerce_resolved`.
 */
export type WikiResolvedSlotValue = string | string[] | null;

type WikiPageShared = {
  subject_key: string;
  /** Canonical URL slug for this page (wiki-subject-slugs.v1). */
  subject_slug?: string;
  /** Snapshot node identity: the key form the neighborhood route takes. */
  node_id: string;
  claims_truncated: boolean;
  relationships: { in: WikiRelationshipRow[]; out: WikiRelationshipRow[] };
  contradictions_and_invalidations: WikiInvalidationRow[];
  unknowns: { claim_types: string[] };
  snapshot_as_of: string;
  receipt?: WikiReceipt;
};

/**
 * One `[[wiki link]]` as `wiki_page` resolves it for wiki_article pages:
 * the canonical target key, the display name to render, and whether the
 * target already exists (false is the create/red-link affordance).
 */
export type WikiArticleLinkRow = {
  subject_key: string;
  display_name: string;
  exists: boolean;
};

/**
 * Freeform markdown article (the sixth kind, living-wiki UX slice). Exactly
 * the PUT/GET envelope pinned with the substrate worker: `body` is markdown
 * source and `links` is the server-resolved `[[…]]` set. The shared shell is
 * deliberately partial — `node_id` and `snapshot_as_of` are nullable because
 * an article need not belong to a snapshot — and the claim/relationship block
 * is absent. Returned read-your-writes by GET as well as PUT.
 */
export type WikiArticlePayload = {
  kind: 'wiki_article';
  subject_key: string;
  /** Canonical URL slug (article namespace identity; wiki-subject-slugs.v1). */
  subject_slug?: string;
  title: string;
  body: string;
  links: WikiArticleLinkRow[];
  node_id: string | null;
  snapshot_as_of: string | null;
  /**
   * Whether the signed-in user may save or restore this article. Server-stamped
   * from the same role rule the write enforces (a viewer is read-only), so the
   * page can disable Edit before a draft is typed. Required: a payload without
   * it is treated as read-only (fail closed) rather than guessed writable.
   */
  can_edit?: boolean;
  receipt?: WikiReceipt;
};

/** One row of an article's revision history (newest first), as the list route serves it. */
export type WikiRevisionRow = {
  revision_id: string;
  revision_number: number;
  /** Display name of the saver; the server's unknown-author label when unresolved. */
  author: string;
  created_at: string;
  /** Empty string when the saver gave none. */
  reason: string;
  is_current: boolean;
};

export type WikiRevisionListPayload = {
  subject_key: string;
  revisions: WikiRevisionRow[];
  total: number;
  offset: number;
  limit: number;
};

export type WikiRevisionDiffOp = 'equal' | 'delete' | 'insert';

export type WikiRevisionDiffLine = { op: WikiRevisionDiffOp; text: string };

/** Line diff `from` -> `to` between two revisions of one article. */
export type WikiRevisionDiffPayload = {
  subject_key: string;
  from: WikiRevisionRow & { title: string; restored_from_revision_number: number | null };
  to: WikiRevisionRow & { title: string; restored_from_revision_number: number | null };
  title_changed: boolean;
  changes: WikiRevisionDiffLine[];
  changed: boolean;
};

/**
 * One wiki page, discriminated on `kind` exactly as serialized. Document kinds
 * (playbook, motion_brief) carry their document fields and the binding-freshness
 * shape; claim kinds carry the claim-freshness shape; wiki_article carries its
 * markdown envelope. The free-form JSON the
 * backend keeps untyped (exemplars, adjustments, approvals) stays deliberately
 * opaque here rather than guessed; `bindings_resolved` is narrowed to the
 * pinned ResolvedSlotValue contract the write boundary enforces.
 */
export type WikiPagePayload =
  | WikiArticlePayload
  | (WikiPageShared & {
      kind: 'entity';
      identity: WikiEntityIdentity;
      claims: WikiClaimRow[];
      freshness: WikiClaimFreshness;
    })
  | (WikiPageShared & {
      kind: 'concept';
      identity: WikiConceptIdentity;
      claims: WikiConceptClaimRow[];
      freshness: WikiClaimFreshness;
    })
  | (WikiPageShared & {
      kind: 'cluster';
      identity: WikiClusterIdentity;
      claims: WikiClaimRow[];
      members: WikiSubjectSummary[];
      freshness: WikiClaimFreshness;
    })
  | (WikiPageShared & {
      kind: 'playbook';
      identity: WikiPlaybookIdentity;
      claims: WikiClaimRow[];
      slots: WikiPlaybookSlotRow[];
      bindings: WikiPlaybookBindingRow[];
      chain: WikiChainStage[];
      exemplars: readonly unknown[];
      used_by_brief: WikiUsedByBriefRow[];
      freshness: WikiBindingFreshness;
    })
  | (WikiPageShared & {
      kind: 'motion_brief';
      identity: WikiMotionBriefIdentity;
      claims: WikiClaimRow[];
      playbook: WikiMotionBriefPlaybookRef;
      bindings_resolved: Readonly<Record<string, WikiResolvedSlotValue>>;
      adjustments: readonly unknown[];
      approvals: readonly unknown[];
      freshness: WikiBindingFreshness;
    });

export type WikiIndexPayload = {
  snapshot_id: string;
  snapshot_as_of: string;
  subjects: WikiSubjectSummary[];
  pagination: WikiPagination;
  receipt?: WikiReceipt;
};

export type WikiBacklinkRow = {
  relationship_type: string;
  direction: 'in' | 'out';
  other_subject_key: string;
  /** Canonical URL slug for the other subject (wiki-subject-slugs.v1). */
  other_subject_slug?: string;
  other_display_name: string;
  weight: number;
  evidence_revision_id: string | null;
  origin: 'snapshot';
};

export type WikiBacklinksPayload =
  | {
      subject_key: string;
      subject_slug?: string;
      origin: 'snapshot';
      backlinks: WikiBacklinkRow[];
      truncated: boolean;
      pagination: WikiPagination;
      receipt?: WikiReceipt;
    }
  | {
      subject_key: string;
      subject_slug?: string;
      origin: 'live_expand';
      backlinks: [];
      expansion: { objects: unknown[]; relationships: unknown[] };
      expansion_receipt: WikiReceipt | null;
      receipt: WikiReceipt | null;
      pagination: WikiPagination;
    };

export type WikiNeighborhoodEdge = {
  source: string;
  target: string;
  source_subject_slug?: string;
  target_subject_slug?: string;
  relationship_type: string;
  weight: number;
};

export type WikiNeighborhoodPayload = {
  snapshot_id: string;
  root: WikiSubjectSummary;
  neighborhood: {
    depth: number;
    nodes: WikiSubjectSummary[];
    edges: WikiNeighborhoodEdge[];
    truncated: boolean;
  };
  receipt?: WikiReceipt;
};

export type WikiCorrectionRequest = {
  note: string;
  flagged_claim?: string;
};

export type WikiCorrectionPayload = {
  subject_key: string;
  correction_revision_id: string;
  candidate_id: string;
  candidate: {
    candidate_id: string;
    candidate_hash: string;
    evidence_hash: string;
    derivation_hash: string;
    activates_knowledge: boolean;
    receipt?: WikiReceipt;
  };
};
