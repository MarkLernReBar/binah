import { requestJson } from '@/data/apiClient';

export type KnowledgeEvidence = {
  evidence_id?: string;
  id?: string;
  source_type: string;
  source_ref: string;
  observed_at: string;
  locator?: Record<string, unknown>;
  excerpt?: {
    text: string;
    speaker?: string | null;
    start?: string | null;
    end?: string | null;
  } | null;
  open_label?: string | null;
  open_href?: string | null;
};

export type KnowledgeClaim = {
  claim_id: string;
  /** Claim type as the workspace read emits it; effect-record types are not graph nodes. */
  claim_type?: string;
  projection_id: string;
  object_type: string;
  subject_ref: string;
  text: string;
  authority: { key: string; type: string; version: string };
  epistemic_class: string;
  revision_number: number;
  anchor_refs?: string[];
  context_dimensions: Record<string, string[]>;
  payload?: Record<string, unknown>;
  derivation?: Record<string, unknown>;
  supersedes_revision_id?: string | null;
  as_of: string;
  valid_until: string | null;
  evidence: KnowledgeEvidence[];
  contradiction_refs: string[];
  usage?: { count: number; last_used_at: string | null };
  history?: Array<{
    revision_id: string;
    revision_number: number;
    status: 'current' | 'superseded' | 'retracted' | 'invalidated';
    text: string;
    as_of: string;
    valid_until?: string | null;
    created_at: string;
    evidence?: KnowledgeEvidence[];
  }>;
};

export type KnowledgeCandidate = {
  reflection?: {
    kind: string;
    as_of: string;
    supporting_input_count: number;
    opposing_input_count: number;
    unknowns: string[];
    proposed_next_step: string;
    coverage: { truncated: boolean };
    supporting_evidence: KnowledgeEvidence[];
    opposing_evidence: KnowledgeEvidence[];
  } | null;
  id: string;
  claim_type: string;
  subject_ref: string;
  text: string;
  epistemic_class: string;
  context_dimensions: Record<string, string[]>;
  created_at: string;
  compiler: { key: string; version: string; kind: string };
  risk: 'low' | 'high' | 'unknown';
  evidence: KnowledgeEvidence[];
};

export type KnowledgeClaimSummary = Pick<
  KnowledgeClaim,
  | 'claim_id'
  | 'projection_id'
  | 'subject_ref'
  | 'text'
  | 'authority'
  | 'revision_number'
  | 'evidence'
>;

export type KnowledgeCandidateReview = KnowledgeCandidate & {
  source: { provider_key: string; object_type: string; source_ref: string; revision_id: string };
  current_claim: KnowledgeClaimSummary | null;
  allowed_actions: Array<'accept' | 'reject' | 'correct'>;
  decision_href: string;
};

export type KnowledgeCandidateDetail = {
  candidate: KnowledgeCandidateReview & {
    payload: Record<string, unknown>;
    anchor_refs: string[];
    derivation: Record<string, unknown>;
    candidate_hash: string;
    evidence_hash: string;
  };
};

export type KnowledgeConflict = {
  id: string;
  claim_type: string;
  subject_ref: string;
  claims: KnowledgeClaimSummary[];
  evidence: KnowledgeEvidence[];
  allowed_actions: Array<'correct' | 'retract'>;
};

export type KnowledgeDecisionReceipt = {
  receipt_id?: string;
  request_id?: string;
};

export type KnowledgeClaimDecision = {
  status: 'corrected' | 'retracted';
  projection_id: string;
  accepted_revision_id: string;
  candidate_id?: string;
  supersedes_revision_id?: string;
  receipt?: KnowledgeDecisionReceipt;
  review_href: string;
};

export type KnowledgeClaimAudit = {
  requested_claim_id: string;
  projection_id: string;
  status: 'active' | 'retracted' | 'invalidated';
  active: boolean;
  revision: KnowledgeClaim;
  history: NonNullable<KnowledgeClaim['history']>;
  withdrawal: {
    reason: string;
    authority_key: string;
    authority_receipt_ref: string;
    receipt_id: string;
    created_at: string;
  } | null;
  allowed_actions: Array<'retract'>;
};

export type KnowledgeAccessGrantAssignment = {
  grant_key: string;
  grant_label: string;
  status: 'active' | 'revoked';
  version: number;
  last_decision: {
    decision: 'grant' | 'revoke';
    reason: string;
    decided_at: string;
    receipt_id: string;
  };
};

export type KnowledgeAccessGrantMember = {
  member_id: string;
  display_name: string;
  email: string | null;
  role_label: string;
};

export type KnowledgeAccessGrantsPayload = {
  schema_version: 'knowledge-access-grants.v1';
  members: KnowledgeAccessGrantMember[];
  selected_member:
    | (KnowledgeAccessGrantMember & {
        assignments: KnowledgeAccessGrantAssignment[];
      })
    | null;
  grant_catalog: Array<{
    grant_key: string;
    label: string;
    policy_refs: Array<{ policy_ref: string; label: string; version: number }>;
    assignable: boolean;
  }>;
  pagination: { next_cursor: string };
};

export type KnowledgeAccessGrantDecision = {
  assignment: Pick<
    KnowledgeAccessGrantAssignment,
    'grant_key' | 'grant_label' | 'status' | 'version'
  > & {
    assignment_id: string;
    member_id: string;
  };
  receipt: {
    receipt_id: string;
    request_id: string;
    operation: 'decide_access_grant';
    status: 'succeeded';
    created_at: string;
  };
};

export type KnowledgeIdentityReview = {
  id: string;
  status: string;
  receipt: KnowledgeDecisionReceipt & { created_at?: string };
  identities: Array<{
    identity_id: string;
    current_revision_id: string;
    object_type: string;
    canonical_id: string;
    authority: Record<string, string>;
    identifiers: Record<string, string>;
  }>;
  evidence: KnowledgeEvidence[];
  lineage: Array<Record<string, unknown>>;
  decision?: {
    reason: string;
    identity_revision_id: string;
    receipt: KnowledgeDecisionReceipt & { created_at?: string };
  };
  allowed_actions: Array<{
    decision: 'merge' | 'reverse';
    selected_identity_ids: string[];
    expected_revision_ids: Record<string, string>;
    reversal_of_identity_revision_id?: string;
  }>;
};

export type KnowledgeSource = {
  key: string;
  label: string;
  kind: string;
  kind_label: string;
  scope: 'authorized';
  object_count: number;
  claim_count: number;
  evidence_count?: number;
  review_backlog_count?: number;
  /** Compatibility alias for the authorized review backlog. */
  backlog_count?: number;
  last_success?: string | null;
  last_seen: string | null;
  status: 'active' | 'ready' | 'review' | 'stale' | 'attention';
  owner_action: null | { route_id: 'research' | 'integrations'; href: string; label: string };
  operational_health: null | {
    scope: 'organization_provider';
    status: 'healthy' | 'backlog' | 'attention';
    backlog_count: number;
    last_failure: string | null;
    latest_attempt: null | {
      attempt_id: string;
      status: 'queued' | 'running' | 'retrying' | 'succeeded' | 'failed' | 'cancelled';
      attempt_count: number;
      created_at: string;
      completed_at: string | null;
      result_message: string | null;
    };
    recovery: null | { label: string; available: boolean };
  };
};

export type KnowledgeOutcomeLineage = {
  relationship_id: string;
  outcome_claim: {
    claim_id: string;
    projection_id: string;
    text: string;
    occurred_at: string;
    authority: { key: string; type: string; version: string };
  };
  observation: {
    observation_id: string;
    kind: string;
    occurred_at: string;
    observed_at: string | null;
    authoritative_source: { ledger: string; outcome_ref: string };
    execution: { type: string; label: string; run_ref: string; step_ref: string };
  };
  action: { label: string; status: string; effect: string; mode: string; receipt_ref: string };
  /** Claim's citation of the effect ledger entry (Ruling 2). Additive sibling of `action`. */
  effect?: {
    entry_id: string;
    label: string;
    effect: string;
    status: string;
    mode: string;
    actor_ref: string;
    occurred_at: string;
    receipt_ref: string;
  } | null;
  context: { receipt_ref: string };
  evidence: KnowledgeEvidence[];
  owner_action: null | { action_label: string; href: string };
};

export type KnowledgeRelationship = {
  id: string;
  source_projection_id: string;
  target_projection_id: string;
  relationship_type: string;
  evidence_revision_id?: string | null;
  source?: { claim_id?: string; object_type: string; subject_ref: string; text?: string };
  target?: { claim_id?: string; object_type: string; subject_ref: string; text?: string };
};

export type KnowledgeEvolution = {
  projection_id: string;
  status: string;
  object_type: string;
  subject_ref: string;
  text: string;
  revision_number: number | null;
  updated_at: string;
};

export type KnowledgeSelection = {
  mode: 'whole_brain' | 'profile';
  status?: string;
  included_count: number;
  excluded_count: number;
  included_claim_ids: string[];
  /** IDs are deliberately limited to this response page. Counts remain full-scope. */
  page_claim_ids?: string[];
  excluded: Array<{ claim_id?: string; subject_ref?: string; reason?: string }>;
  excluded_reason_counts?: Record<string, number>;
  missing_required_sources?: string[];
  selection_hash?: string;
  lens_hash?: string;
  receipt?: { receipt_id?: string; request_id?: string; selection_hash?: string };
};

export type KnowledgePagination = {
  count: number;
  returned_count: number;
  page_size: number;
  has_more: boolean;
  next_cursor: string;
};

/** The tab intents the workspace read accepts. A tab names what it renders; the server
 * decides which payload keys that implies and omits the rest, so a section that was
 * not requested is absent rather than an empty list. */
export type KnowledgeWorkspaceSection = 'profiles' | 'sources' | 'explore' | 'all';

export type KnowledgeWorkspacePayload = {
  summary?: {
    accepted_count: number;
    learned_this_week: number;
    contested_count: number;
    pending_review_count: number;
    stale_count: number;
    used_today: number;
    newest_as_of?: string | null;
  };
  claims?: KnowledgeClaim[];
  candidates?: KnowledgeCandidate[];
  sources?: KnowledgeSource[];
  relationships?: KnowledgeRelationship[];
  evolution?: KnowledgeEvolution[];
  selection: KnowledgeSelection;
  pagination: KnowledgePagination;
  selected_profile: { id: string; slug: string; name: string; revision: number } | null;
  can_manage: boolean;
};

export type KnowledgeClaimDetail = {
  requested_claim_id: string;
  requested_revision_status: 'current' | 'superseded';
  claim: KnowledgeClaim;
  relationships: KnowledgeRelationship[];
  outcome_lineage?: KnowledgeOutcomeLineage[];
  receipt?: { receipt_id?: string; request_id?: string };
};

export type KnowledgeProfileComparison = {
  mode: 'profile_comparison';
  profiles: {
    left: { id: string; slug: string; name: string; revision: number };
    right: { id: string; slug: string; name: string; revision: number };
  };
  selections: {
    left: Pick<
      KnowledgeSelection,
      'included_count' | 'excluded_count' | 'selection_hash' | 'lens_hash' | 'receipt'
    >;
    right: Pick<
      KnowledgeSelection,
      'included_count' | 'excluded_count' | 'selection_hash' | 'lens_hash' | 'receipt'
    >;
  };
  counts: { shared: number; left_only: number; right_only: number; union: number };
  partition: 'shared' | 'left_only' | 'right_only';
  claims: KnowledgeClaim[];
  pagination: KnowledgePagination;
};

export type ContextProfileDetail = {
  id: string;
  name: string;
  slug: string;
  description: string;
  profile_type: string;
  applies_to_surfaces: string[];
  applies_to_engines: string[];
  contract_version: number;
  dimension_filters: {
    include: Record<string, string[]>;
    exclude: Record<string, string[]>;
    inherit_unscoped: boolean;
  };
  source_rules: {
    eligible: string[];
    required: string[];
    suppressed: string[];
    weights: Record<string, number>;
  };
  conflict_policy: {
    on_unresolved: 'return_partial' | 'deny' | 'interrupt_for_review';
    precedence: string[];
  };
  is_default: boolean;
  is_active: boolean;
  updated_at: string;
};

export async function fetchKnowledgeWorkspace(options: {
  /** Required: every caller states what it renders, so no caller pays for the rest. */
  sections: KnowledgeWorkspaceSection;
  search?: string;
  profile?: string;
  pageSize?: number;
  cursor?: string;
}): Promise<KnowledgeWorkspacePayload> {
  const params = new URLSearchParams();
  if (options.sections) params.set('sections', options.sections);
  if (options.search?.trim()) params.set('search', options.search.trim());
  if (options.profile?.trim()) params.set('profile', options.profile.trim());
  if (options.pageSize) params.set('page_size', String(options.pageSize));
  if (options.cursor) params.set('cursor', options.cursor);
  const query = params.toString();
  return requestJson<KnowledgeWorkspacePayload>(
    `/organization-knowledge/workspace/${query ? `?${query}` : ''}`
  );
}

export async function fetchKnowledgeClaim(claimId: string): Promise<KnowledgeClaimDetail> {
  return requestJson<KnowledgeClaimDetail>(
    `/organization-knowledge/claims/${encodeURIComponent(claimId)}/`
  );
}

export async function fetchKnowledgeCandidates(
  options: {
    search?: string;
    reflectionOnly?: boolean;
    pageSize?: number;
    cursor?: string;
  } = {}
): Promise<{ candidates: KnowledgeCandidateReview[]; pagination: KnowledgePagination }> {
  const params = new URLSearchParams();
  if (options.search?.trim()) params.set('search', options.search.trim());
  if (options.pageSize) params.set('page_size', String(options.pageSize));
  if (options.cursor) params.set('cursor', options.cursor);
  if (options.reflectionOnly) params.set('kind', 'reflection');
  const query = params.toString();
  return requestJson(`/organization-knowledge/candidates/${query ? `?${query}` : ''}`);
}

export async function fetchKnowledgeCandidate(
  candidateId: string
): Promise<KnowledgeCandidateDetail> {
  return requestJson(`/organization-knowledge/candidates/${encodeURIComponent(candidateId)}/`);
}

export async function fetchKnowledgeConflicts(
  options: {
    pageSize?: number;
    cursor?: string;
  } = {}
): Promise<{ conflicts: KnowledgeConflict[]; pagination: KnowledgePagination }> {
  const params = new URLSearchParams();
  if (options.pageSize) params.set('page_size', String(options.pageSize));
  if (options.cursor) params.set('cursor', options.cursor);
  const query = params.toString();
  return requestJson(`/organization-knowledge/conflicts/${query ? `?${query}` : ''}`);
}

export async function fetchKnowledgeClaimAudit(claimId: string): Promise<KnowledgeClaimAudit> {
  return requestJson(`/organization-knowledge/claims/${encodeURIComponent(claimId)}/review/`);
}

export async function fetchKnowledgeAccessGrants(
  options: { search?: string; memberId?: string; pageSize?: number; cursor?: string } = {}
): Promise<KnowledgeAccessGrantsPayload> {
  const params = new URLSearchParams();
  if (options.search?.trim()) params.set('search', options.search.trim());
  if (options.memberId) params.set('member_id', options.memberId);
  if (options.pageSize) params.set('page_size', String(options.pageSize));
  if (options.cursor) params.set('cursor', options.cursor);
  const query = params.toString();
  return requestJson(`/organization-knowledge/access-grants/${query ? `?${query}` : ''}`);
}

export async function decideKnowledgeAccessGrant(decision: {
  decision: 'grant' | 'revoke';
  member_id: string;
  grant_key: string;
  expected_version: number;
  reason: string;
  idempotency_key: string;
}): Promise<KnowledgeAccessGrantDecision> {
  return requestJson('/organization-knowledge/access-grants/decision/', {
    method: 'POST',
    body: JSON.stringify(decision),
  });
}

export async function recoverKnowledgeSource(
  sourceKey: string,
  idempotencyKey: string
): Promise<{
  provider: { key: string; label: string };
  status: 'queued';
  attempt: {
    attempt_id: string;
    status: 'queued' | 'running' | 'retrying' | 'succeeded' | 'failed' | 'cancelled';
    attempt_count: number;
    created_at: string;
    completed_at: string | null;
  };
  receipt: { receipt_id: string; request_id: string };
}> {
  return requestJson(`/organization-knowledge/sources/${encodeURIComponent(sourceKey)}/recover/`, {
    method: 'POST',
    body: JSON.stringify({ idempotency_key: idempotencyKey }),
  });
}

export async function decideKnowledgeClaim(
  claimId: string,
  decision:
    | {
        decision: 'correct';
        replacement_candidate_id: string;
        expected_current_revision_id: string;
        reason: string;
      }
    | { decision: 'retract'; expected_current_revision_id: string; reason: string }
): Promise<KnowledgeClaimDecision> {
  return requestJson(`/organization-knowledge/claims/${encodeURIComponent(claimId)}/decision/`, {
    method: 'POST',
    body: JSON.stringify(decision),
  });
}

export async function fetchKnowledgeIdentityReviews(
  options: {
    pageSize?: number;
    cursor?: string;
  } = {}
): Promise<{ reviews: KnowledgeIdentityReview[]; pagination: KnowledgePagination }> {
  const params = new URLSearchParams();
  if (options.pageSize) params.set('page_size', String(options.pageSize));
  if (options.cursor) params.set('cursor', options.cursor);
  const query = params.toString();
  return requestJson(`/organization-knowledge/identity-reviews/${query ? `?${query}` : ''}`);
}

export async function fetchKnowledgeIdentityReview(
  reviewId: string
): Promise<{ review: KnowledgeIdentityReview }> {
  return requestJson(`/organization-knowledge/identity-reviews/${encodeURIComponent(reviewId)}/`);
}

export async function decideKnowledgeIdentityReview(
  reviewId: string,
  decision: {
    decision: 'merge' | 'reverse';
    selected_identity_ids: string[];
    selected_evidence_ids: string[];
    expected_revision_ids: Record<string, string>;
    reason: string;
    reversal_of_identity_revision_id?: string;
  }
): Promise<{
  status: string;
  review_id: string;
  review_href: string;
  next_review_href?: string;
  identity_revision_id: string;
  receipt: KnowledgeDecisionReceipt;
  lineage: Array<Record<string, unknown>>;
}> {
  return requestJson(
    `/organization-knowledge/identity-reviews/${encodeURIComponent(reviewId)}/decision/`,
    {
      method: 'POST',
      body: JSON.stringify(decision),
    }
  );
}

export async function compareKnowledgeProfiles(options: {
  leftProfile: string;
  rightProfile: string;
  partition: KnowledgeProfileComparison['partition'];
  pageSize?: number;
  cursor?: string;
}): Promise<KnowledgeProfileComparison> {
  return requestJson<KnowledgeProfileComparison>('/organization-knowledge/workspace/', {
    method: 'POST',
    body: JSON.stringify({
      operation: 'compare_context_profiles',
      left_profile: options.leftProfile,
      right_profile: options.rightProfile,
      partition: options.partition,
      page_size: options.pageSize ?? 72,
      ...(options.cursor ? { cursor: options.cursor } : {}),
    }),
  });
}

export async function fetchKnowledgeProfiles(): Promise<ContextProfileDetail[]> {
  const payload = await requestJson<ContextProfileDetail[] | { results?: ContextProfileDetail[] }>(
    '/context-profiles/?is_active=true'
  );
  return Array.isArray(payload) ? payload : (payload.results ?? []);
}

export async function previewKnowledgeProfile(
  profileId: string,
  selectionLens: {
    schema_version: 'context-profile-lens.v1';
    dimensions: ContextProfileDetail['dimension_filters'];
    sources: ContextProfileDetail['source_rules'];
    conflicts: ContextProfileDetail['conflict_policy'];
  }
): Promise<KnowledgeSelection> {
  return requestJson<KnowledgeSelection>('/organization-knowledge/workspace/', {
    method: 'POST',
    body: JSON.stringify({
      operation: 'preview_context_profile',
      profile: profileId,
      selection_lens: selectionLens,
    }),
  });
}

export async function saveKnowledgeProfile(
  profileId: string,
  payload: Pick<
    ContextProfileDetail,
    'name' | 'description' | 'dimension_filters' | 'source_rules' | 'conflict_policy'
  >
): Promise<ContextProfileDetail> {
  return requestJson<ContextProfileDetail>(`/context-profiles/${encodeURIComponent(profileId)}/`, {
    method: 'PATCH',
    body: JSON.stringify(payload),
  });
}

export async function createKnowledgeProfile(payload: {
  name: string;
  slug: string;
  description: string;
}): Promise<ContextProfileDetail> {
  return requestJson<ContextProfileDetail>('/context-profiles/', {
    method: 'POST',
    body: JSON.stringify({
      ...payload,
      profile_type: 'general',
      applies_to_surfaces: ['aria_platform', 'sequence_builder', 'content_generation'],
      applies_to_engines: ['global_assistant', 'outbound_engine'],
      dimension_filters: { include: {}, exclude: {}, inherit_unscoped: true },
      source_rules: { eligible: [], required: [], suppressed: [], weights: {} },
      conflict_policy: { on_unresolved: 'return_partial', precedence: ['freshness', 'weight'] },
      is_active: true,
      is_default: false,
    }),
  });
}

export async function decideKnowledgeCandidate(
  candidateId: string,
  decision: 'accept' | 'reject',
  reason = ''
): Promise<{ status: string; receipt?: { receipt_id?: string } }> {
  return requestJson<{ status: string; receipt?: { receipt_id?: string } }>(
    `/organization-knowledge/candidates/${encodeURIComponent(candidateId)}/decision/`,
    {
      method: 'POST',
      body: JSON.stringify({ decision, reason }),
    }
  );
}
