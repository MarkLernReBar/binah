/**
 * Raw backend payloads for the AI Trainer surface.
 *
 * Contract source: ``backend/trainer`` (mounted at ``/api/v1/trainer/``). Every
 * route is same-origin, session-cookie authenticated, and org-scoped: the
 * organization comes from the session, never from a query parameter or body.
 * Writes are CSRF-checked by the server, so the client echoes ``X-CSRFToken``
 * (``@/data/apiClient`` does that for every unsafe method).
 *
 * Shapes here mirror the wire format exactly (snake_case). UI code consumes the
 * mapped view models from ``adapters.ts`` instead — no raw payload reaches a
 * component.
 */

/** ``"generating" | "prescreening" | "ready" | "in_progress" | "completed" | "applied" | "discarded"`` */
export type TrainerSessionStatus = string;

/** ``"initial_calibration" | "recentering"`` */
export type TrainerSessionPurpose = string;

/** ``"pending" | "passed" | "failed" | "excluded"`` */
export type TrainerPrescreenStatus = string;

export type TrainerRecenterRunPayload = {
  session_id: string;
  context_profile_id: string;
  context_profile_name: string;
  /** ``"scheduled" | "manual"`` */
  trigger: string;
  status: TrainerSessionStatus;
  /** ``"pending_admin_review" | "accepted_by_admin" | "rejected_by_admin"`` */
  review_status: string | null;
  source_session_id: string | null;
  created_at: string;
  applied_at: string | null;
};

export type TrainerRecenterRunsResponse = {
  runs: TrainerRecenterRunPayload[];
  count: number;
};

export type TrainerAuditEventDetailsPayload = {
  winning_variant_key?: string | null;
  data_source_weights?: Record<string, number>;
  weight_deltas?: Record<string, number>;
  source_session_id?: string | null;
  recenter_session_id?: string | null;
  interval_days?: number | null;
};

export type TrainerAuditEventPayload = {
  context_profile_id: string;
  context_profile_name: string;
  /** ``"preferences_applied" | "scheduled_recenter_created"`` */
  event_type: string;
  session_id: string | null;
  recorded_at: string;
  review_status: string | null;
  /** Human-usable sentence prepared by the backend. */
  summary: string;
  details: TrainerAuditEventDetailsPayload;
};

export type TrainerAuditTrailResponse = {
  events: TrainerAuditEventPayload[];
  count: number;
};

export type TrainerCandidatePayload = {
  subject?: string;
  body?: string;
  variant_key?: string;
};

export type TrainerComparisonPayload = {
  id: string;
  contact_ref: Record<string, unknown>;
  candidate_a: TrainerCandidatePayload;
  candidate_b: TrainerCandidatePayload;
  /** True when the pair was shown reversed, so "A" on screen was candidate_b. */
  presentation_order_swapped: boolean;
  /** ``"a" | "b" | "neither" | null`` */
  choice: string | null;
  edit_text: string;
  prescreen_status: TrainerPrescreenStatus;
};

export type TrainerAppliedWeightsReviewPayload = {
  session_id: string;
  context_profile_id: string;
  context_profile_name: string;
  context_profile_slug: string;
  winning_variant_key: string | null;
  variant_win_counts: Record<string, number>;
  data_source_weights: Record<string, number>;
  applied_at: string | null;
  applied_by_id: number | null;
  review_status: string;
};

export type TrainerPrescreenSummaryPayload = {
  target_comparisons_per_user: number;
  passed_comparisons: number;
  counts_by_status: Record<string, number>;
  meets_target: boolean;
  operator_approved: boolean;
};

/**
 * What this actor may do, resolved by the SERVER from the membership row.
 *
 * The screen never derives this from a role string it read somewhere else: the
 * authority is ``users.access_roles`` on the server, and a client-side copy would
 * be a second, drifting answer. The buttons are advisory; every one of these
 * decisions is enforced again on the request.
 */
export type TrainerCapabilitiesPayload = {
  role: string;
  can_author: boolean;
  can_prescreen: boolean;
  can_approve: boolean;
  can_decide: boolean;
  can_apply: boolean;
  can_review: boolean;
};

/**
 * Whether this workspace can score anything, and the sentence that says why not.
 *
 * ``reason`` is shown verbatim: "The trainer's model is not configured
 * (provider_settings_missing)." is actionable in a way that "scoring failed" is
 * not.
 */
export type TrainerJudgePayload = {
  available: boolean;
  reason_code: string;
  reason: string;
  provider: string | null;
  model: string | null;
};

/** One imported pair, as the authoring administrator sees it. */
export type TrainerPairPayload = {
  id: string;
  assigned_to: string;
  prescreen_status: TrainerPrescreenStatus;
  /** ``"a" | "b" | "neither" | null`` */
  choice: string | null;
  /** The judge's derived 0-100 score per side, or null before scoring. */
  score_a: number | null;
  score_b: number | null;
  /** Why the pre-screen could not score this pair, when it could not. */
  judge_refusal: string;
  created_at: string;
  completed_at: string | null;
};

export type TrainerWeightingVariantPayload = {
  variant_key: string;
  label: string;
  data_source_weights: Record<string, number>;
};

export type TrainerSessionDetailResponse = {
  id: string;
  status: TrainerSessionStatus;
  purpose: TrainerSessionPurpose;
  context_profile_id: string;
  context_profile_name: string;
  operator_approved: boolean;
  prescreen_summary: TrainerPrescreenSummaryPayload;
  comparisons_total: number;
  comparisons_completed: number;
  comparisons_pending: number;
  next_comparison: TrainerComparisonPayload | null;
  applied_weights_review: TrainerAppliedWeightsReviewPayload | null;
  capabilities: TrainerCapabilitiesPayload;
  /** Administrator block. Absent for a member. */
  operator_approved_at?: string;
  operator_approved_by?: string;
  prescreen_floor_score?: number;
  target_comparisons_per_user?: number;
  weighting_variants?: TrainerWeightingVariantPayload[];
  ready_for_decisions?: boolean;
  judge?: TrainerJudgePayload;
  pairs?: TrainerPairPayload[];
};

export type TrainerSessionListRowPayload = {
  id: string;
  status: TrainerSessionStatus;
  purpose: TrainerSessionPurpose;
  context_profile_id: string;
  context_profile_name: string;
  operator_approved: boolean;
  comparisons_total: number;
  comparisons_completed: number;
  comparisons_pending: number;
  /** Pairs that cleared the pre-screen, within the row's scope. */
  comparisons_passed: number;
  /** The session's passed-pair target; the gate needs this many. */
  prescreen_target: number;
  created_at: string;
};

export type TrainerSessionListResponse = {
  sessions: TrainerSessionListRowPayload[];
  count: number;
  /** ``"organization"`` for an administrator, ``"assigned"`` for a member. */
  scope: string;
  capabilities: TrainerCapabilitiesPayload;
  judge: TrainerJudgePayload;
};

/** The authoring readback: one shape for create, import, prescreen and approve. */
export type TrainerSessionWorkflowResponse = {
  id: string;
  status: TrainerSessionStatus;
  purpose: TrainerSessionPurpose;
  context_profile_id: string;
  context_profile_name: string;
  context_profile_slug: string;
  operator_approved: boolean;
  operator_approved_at: string | null;
  operator_approved_by: string;
  prescreen_summary: TrainerPrescreenSummaryPayload;
  prescreen_floor_score: number;
  target_comparisons_per_user: number;
  weighting_variants: TrainerWeightingVariantPayload[];
  ready_for_decisions: boolean;
  judge: TrainerJudgePayload;
  pairs: TrainerPairPayload[];
  created_at: string;
  imported_count?: number;
  imported_ids?: string[];
};

export type TrainerCreateSessionRequest = {
  context_profile_id: string;
  purpose?: TrainerSessionPurpose;
  target_comparisons_per_user?: number;
  prescreen_floor_score?: number;
};

/**
 * One pair, as an administrator supplies it. There is deliberately no score
 * field: the server refuses a body carrying one (``client_supplied_verdict``).
 */
export type TrainerComparisonImportRow = {
  /** Email of an active member; omitted means the importing administrator. */
  assigned_to?: string;
  contact_ref?: Record<string, unknown>;
  subject_a: string;
  body_a: string;
  variant_key_a?: string;
  subject_b: string;
  body_b: string;
  variant_key_b?: string;
  presentation_order_swapped?: boolean;
};

export type TrainerComparisonImportRequest = {
  comparisons: TrainerComparisonImportRow[];
};

/** A context profile an administrator can calibrate against. */
export type TrainerProfileOptionPayload = {
  id: string;
  name: string;
  profile_type: string;
  is_active: boolean;
};

export type TrainerCreateProfileRequest = {
  name: string;
  slug: string;
  profile_type: string;
};

export type TrainerPickRequest = {
  /** ``"a" | "b" | "neither"`` */
  choice: 'a' | 'b' | 'neither';
  edit_text?: string;
};

export type TrainerPickResponse = {
  comparison: TrainerComparisonPayload;
  comparisons_pending: number;
  session_status: TrainerSessionStatus;
  ingestion: {
    ingested: boolean;
    reason?: string;
    content_edit_id?: string;
    learning_stats?: Record<string, number>;
  };
  /**
   * Present only when this decision closed the session. A non-applied result
   * carries the reason it did not apply (``comparisons_pending``,
   * ``no_variant_keys_in_choices``, …), which the screen shows verbatim rather
   * than hiding behind a generic failure.
   */
  apply: TrainerApplyResponse | null;
};

export type TrainerApplyResponse = {
  applied: boolean;
  reason?: string;
  context_profile_id?: string;
  winning_variant_key?: string;
  variant_win_counts?: Record<string, number>;
  data_source_weights?: Record<string, number>;
};

export type TrainerRecenterResponse = {
  created: boolean;
  reason?: string;
  session_id?: string;
  recenter_session_id?: string;
  source_session_id?: string;
  purpose?: TrainerSessionPurpose;
  applied_weights_review?: TrainerAppliedWeightsReviewPayload | null;
};

export type TrainerReviewResponse = {
  recorded: boolean;
  reason?: string;
  decision?: 'accepted' | 'rejected';
  review_status?: string;
  applied_weights_review?: TrainerAppliedWeightsReviewPayload | null;
};

export type TrainerCalibrationHistoryResponse = {
  applied_sessions: Array<{
    session_id: string;
    purpose: TrainerSessionPurpose;
    applied_at: string | null;
    context_profile_id: string;
    context_profile_name: string;
    data_source_weights: Record<string, number>;
    review_status: string | null;
    winning_variant_key: string | null;
    review_decision: string | null;
  }>;
  audit_events: Array<Record<string, unknown>>;
};
