/**
 * Synthetic payloads shaped exactly like the trainer API responses.
 *
 * Kept in a test module rather than beside the adapters (the source tree exported
 * these from ``data/trainerAdapters.ts`` for its MSW handlers): the production
 * bundle has no business shipping demo training data. Nothing here is customer
 * data — every value is invented for the fixtures.
 */

import type {
  TrainerAuditEventPayload,
  TrainerAuditTrailResponse,
  TrainerCapabilitiesPayload,
  TrainerJudgePayload,
  TrainerPairPayload,
  TrainerProfileOptionPayload,
  TrainerRecenterRunsResponse,
  TrainerSessionDetailResponse,
  TrainerSessionListResponse,
} from './contracts';

export const TRAINER_API_ROOT = '*/api/v1/trainer';
export const CONTEXT_PROFILES_URL = '*/api/v1/context-profiles/';

export function recenterRunsPayload(): TrainerRecenterRunsResponse {
  const runs = [
    {
      session_id: '7c1f5e0a-1f0f-4a3f-9a44-6a1b3f6f2a01',
      context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
      context_profile_name: 'Outbound messaging profile',
      trigger: 'scheduled',
      status: 'ready',
      review_status: 'pending_admin_review',
      source_session_id: '0d9f2b34-5c6d-4e7f-8a9b-0c1d2e3f4a5b',
      created_at: '2026-07-16T07:00:00.000Z',
      applied_at: null,
    },
    {
      session_id: '9e2d7c4b-3a2b-4c5d-8e9f-1a2b3c4d5e6f',
      context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
      context_profile_name: 'Outbound messaging profile',
      trigger: 'manual',
      status: 'applied',
      review_status: 'accepted_by_admin',
      source_session_id: null,
      created_at: '2026-07-09T15:40:00.000Z',
      applied_at: '2026-07-09T18:22:00.000Z',
    },
  ];
  return { runs, count: runs.length };
}

export function auditTrailPayload(): TrainerAuditTrailResponse {
  const events: TrainerAuditEventPayload[] = [
    {
      context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
      context_profile_name: 'Outbound messaging profile',
      event_type: 'scheduled_recenter_created',
      session_id: '7c1f5e0a-1f0f-4a3f-9a44-6a1b3f6f2a01',
      recorded_at: '2026-07-09T18:22:30.000Z',
      review_status: null,
      summary:
        'Scheduled re-centering session created (every 14 days)',
      details: {
        winning_variant_key: null,
        data_source_weights: {},
        weight_deltas: {},
        source_session_id: '9e2d7c4b-3a2b-4c5d-8e9f-1a2b3c4d5e6f',
        recenter_session_id: '7c1f5e0a-1f0f-4a3f-9a44-6a1b3f6f2a01',
        interval_days: 14,
      },
    },
    {
      context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
      context_profile_name: 'Outbound messaging profile',
      event_type: 'preferences_applied',
      session_id: '9e2d7c4b-3a2b-4c5d-8e9f-1a2b3c4d5e6f',
      recorded_at: '2026-07-09T18:22:00.000Z',
      review_status: 'accepted_by_admin',
      summary:
        'Trainer preferences applied — winning variant "Company story heavy"; weights: Company research 50% (-30), Playbook examples 30% (+18), Win stories 20% (+12).',
      details: {
        winning_variant_key: 'company_story_heavy',
        data_source_weights: {
          company_research: 50,
          playbook_examples: 30,
          win_stories: 20,
        },
        weight_deltas: { company_research: -30, playbook_examples: 18, win_stories: 12 },
        source_session_id: null,
        recenter_session_id: null,
        interval_days: null,
      },
    },
  ];
  return { events, count: events.length };
}

export const SESSION_ID = 'aaaaaaaa-1111-4111-8111-111111111111';
export const COMPARISON_ID = 'bbbbbbbb-2222-4222-8222-222222222222';

/** The authority an administrator holds in these fixtures. */
export function adminCapabilities(): TrainerCapabilitiesPayload {
  return {
    role: 'admin',
    can_author: true,
    can_prescreen: true,
    can_approve: true,
    can_decide: true,
    can_apply: true,
    can_review: true,
  };
}

/** The same actor's capabilities with every authoring right removed. */
export function memberCapabilities(): TrainerCapabilitiesPayload {
  return {
    role: 'user',
    can_author: false,
    can_prescreen: false,
    can_approve: false,
    can_decide: true,
    can_apply: false,
    can_review: false,
  };
}

export function judgeReady(): TrainerJudgePayload {
  return {
    available: true,
    reason_code: '',
    reason: '',
    provider: 'openai',
    model: 'gpt-4o-mini',
  };
}

export function judgeMissing(): TrainerJudgePayload {
  return {
    available: false,
    reason_code: 'provider_settings_missing',
    reason: "The trainer's model is not configured (provider_settings_missing).",
    provider: null,
    model: null,
  };
}

export function sessionListPayload(
  overrides: Partial<{
    pending: number;
    capabilities: TrainerCapabilitiesPayload;
    judge: TrainerJudgePayload;
    scope: string;
  }> = {}
): TrainerSessionListResponse {
  return {
    sessions: [
      {
        id: SESSION_ID,
        status: 'ready',
        purpose: 'initial_calibration',
        context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
        context_profile_name: 'Outbound messaging profile',
        operator_approved: true,
        comparisons_total: 3,
        comparisons_completed: 1,
        comparisons_pending: overrides.pending ?? 2,
        comparisons_passed: 3,
        prescreen_target: 1,
        created_at: '2026-07-16T07:00:00.000Z',
      },
    ],
    count: 1,
    scope: overrides.scope ?? 'organization',
    capabilities: overrides.capabilities ?? adminCapabilities(),
    judge: overrides.judge ?? judgeReady(),
  };
}

/** The context profiles an administrator chooses from. */
export function contextProfilesPayload(): TrainerProfileOptionPayload[] {
  return [
    {
      id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
      name: 'Outbound messaging profile',
      profile_type: 'segment',
      is_active: true,
    },
    {
      id: '5cf9b1bb-9e10-4b6d-8e72-3f7a1e4d0c21',
      name: 'Renewals motion',
      profile_type: 'motion',
      is_active: true,
    },
  ];
}

export const PAIR_ID = 'bbbbbbbb-2222-4222-8222-222222222222';

/** One imported pair, as the authoring table renders it. */
export function pairPayload(overrides: Partial<TrainerPairPayload> = {}): TrainerPairPayload {
  return {
    id: PAIR_ID,
    assigned_to: 'member@example.test',
    prescreen_status: 'passed',
    choice: null,
    score_a: 85,
    score_b: 72,
    judge_refusal: '',
    created_at: '2026-07-16T07:05:00.000Z',
    completed_at: null,
    ...overrides,
  };
}

export function sessionDetailPayload({
  swapped = false,
  choice = null as string | null,
  applied = false,
  capabilities = adminCapabilities(),
  pairs = [] as TrainerPairPayload[],
  judge = judgeReady() as TrainerJudgePayload | undefined,
  readyForDecisions = false,
  operatorApproved = true,
}: {
  swapped?: boolean;
  choice?: string | null;
  applied?: boolean;
  capabilities?: TrainerCapabilitiesPayload;
  pairs?: TrainerPairPayload[];
  judge?: TrainerJudgePayload;
  readyForDecisions?: boolean;
  operatorApproved?: boolean;
} = {}): TrainerSessionDetailResponse {
  return {
    id: SESSION_ID,
    status: applied ? 'applied' : 'ready',
    purpose: 'initial_calibration',
    context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
    context_profile_name: 'Outbound messaging profile',
    operator_approved: operatorApproved,
    prescreen_summary: {
      target_comparisons_per_user: 20,
      passed_comparisons: 3,
      counts_by_status: { pending: 0, passed: 3, failed: 0, excluded: 0 },
      meets_target: false,
      operator_approved: operatorApproved,
    },
    comparisons_total: 3,
    comparisons_completed: 1,
    comparisons_pending: 2,
    next_comparison: {
      id: COMPARISON_ID,
      contact_ref: {},
      candidate_a: {
        subject: 'Your Q3 rollout',
        body: 'Saw the warehouse go live — one question about timing.',
        variant_key: 'company_story_heavy',
      },
      candidate_b: {
        subject: 'Quick question',
        body: 'Do you have ten minutes this week?',
        variant_key: 'prospect_signal_heavy',
      },
      presentation_order_swapped: swapped,
      choice,
      edit_text: '',
      prescreen_status: 'passed',
    },
    capabilities,
    operator_approved_at: '2026-07-16T07:02:00.000Z',
    operator_approved_by: 'admin@example.test',
    prescreen_floor_score: 60,
    target_comparisons_per_user: 1,
    weighting_variants: [
      { variant_key: 'baseline', label: 'Current profile weights', data_source_weights: {} },
    ],
    ready_for_decisions: readyForDecisions,
    judge,
    pairs,
    applied_weights_review: applied
      ? {
          session_id: SESSION_ID,
          context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
          context_profile_name: 'Outbound messaging profile',
          context_profile_slug: 'outbound-messaging-profile',
          winning_variant_key: 'company_story_heavy',
          variant_win_counts: { company_story_heavy: 3 },
          data_source_weights: { company_research: 80, prospect_research: 20 },
          applied_at: '2026-07-16T09:00:00.000Z',
          applied_by_id: 1,
          review_status: 'pending_admin_review',
        }
      : null,
  };
}
