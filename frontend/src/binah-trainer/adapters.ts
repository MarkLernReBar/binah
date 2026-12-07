/**
 * Typed view models for the AI Trainer surface.
 *
 * Everything a component renders comes from here — no raw UUIDs, snake_case
 * keys, or wire payloads leak past this module. Ported from
 * ``frontend/src/data/trainerAdapters.ts`` in the source tree, extended with the
 * calibration/session mappings the pair-comparison screen needs.
 *
 * TIMESTAMPS STAY RAW. The mappers run inside the query function, so baking a
 * display zone into the cache would freeze one viewer's zone into another's
 * data. Components format at render time via ``formatTrainerTimestamp``.
 */

import type { BadgeTone } from '@/design-system';
import { formatInstant } from '@/lib/time/formatInstant';
import type {
  TrainerAppliedWeightsReviewPayload,
  TrainerAuditEventPayload,
  TrainerAuditTrailResponse,
  TrainerCandidatePayload,
  TrainerCapabilitiesPayload,
  TrainerComparisonPayload,
  TrainerJudgePayload,
  TrainerPairPayload,
  TrainerPrescreenSummaryPayload,
  TrainerProfileOptionPayload,
  TrainerRecenterRunPayload,
  TrainerRecenterRunsResponse,
  TrainerSessionDetailResponse,
  TrainerSessionListResponse,
  TrainerSessionListRowPayload,
} from './contracts';

export type TrainerLabelView = {
  label: string;
  tone: BadgeTone;
};

export type TrainerRunView = {
  /** Stable list key (backend session id) — never rendered. */
  key: string;
  profileName: string;
  trigger: TrainerLabelView;
  status: TrainerLabelView;
  review: TrainerLabelView | null;
  createdAt: string;
  appliedAt: string | null;
  /** True when this run re-centered from an earlier trainer session. */
  isFollowUp: boolean;
};

export type TrainerWeightView = {
  source: string;
  weightPercent: number;
  weightLabel: string;
  deltaLabel: string | null;
  deltaTone: 'success' | 'danger' | 'neutral';
};

export type TrainerAuditEventView = {
  /** Stable list key — never rendered. */
  key: string;
  profileName: string;
  event: TrainerLabelView;
  review: TrainerLabelView | null;
  recordedAt: string;
  summary: string;
  winningVariantLabel: string | null;
  cadenceLabel: string | null;
  weights: TrainerWeightView[];
};

export type TrainerCandidateView = {
  subject: string;
  body: string;
  variantLabel: string | null;
};

export type TrainerComparisonView = {
  key: string;
  /** The side shown on the LEFT of the pair; ``swap`` says which wire side it is. */
  left: TrainerCandidateView;
  right: TrainerCandidateView;
  /** True when ``left`` is wire ``candidate_b`` — a swap must not be read as a choice. */
  swapped: boolean;
  choice: string | null;
  editText: string;
  prescreen: TrainerLabelView;
};

export type TrainerSessionRowView = {
  key: string;
  profileName: string;
  status: TrainerLabelView;
  purpose: TrainerLabelView;
  operatorApproved: boolean;
  comparisonsTotal: number;
  comparisonsCompleted: number;
  comparisonsPending: number;
  comparisonsPassed: number;
  prescreenTarget: number;
  createdAt: string;
};

/** What the screen is allowed to offer, as the server resolved it. */
export type TrainerCapabilitiesView = {
  role: string;
  canAuthor: boolean;
  canPrescreen: boolean;
  canApprove: boolean;
  canDecide: boolean;
  canApply: boolean;
  canReview: boolean;
};

/**
 * Whether this workspace can score at all.
 *
 * ``available: false`` is not an error state and is rendered as one sentence of
 * fact: an optional model key is optional, and a workspace without one is a
 * workspace that has not finished setting up.
 */
export type TrainerJudgeView = {
  available: boolean;
  reasonCode: string;
  reason: string;
  provider: string | null;
  model: string | null;
  /** ``"openai · gpt-4o-mini"``, or null when nothing is configured. */
  modelLabel: string | null;
};

export type TrainerPairView = {
  key: string;
  assignee: string;
  prescreen: TrainerLabelView;
  choice: TrainerLabelView | null;
  scoreA: number | null;
  scoreB: number | null;
  judgeRefusal: string;
  createdAt: string;
  completedAt: string | null;
};

/** A profile the administrator may calibrate against. */
export type TrainerProfileOptionView = {
  id: string;
  name: string;
  profileType: string;
  isActive: boolean;
};

/** The session list plus the actor's capabilities and the workspace's provider state. */
export type TrainerSessionsOverviewView = {
  rows: TrainerSessionRowView[];
  scope: 'organization' | 'assigned';
  capabilities: TrainerCapabilitiesView;
  judge: TrainerJudgeView;
};

export type TrainerPrescreenSummaryView = {
  passed: number;
  target: number;
  meetsTarget: boolean;
  operatorApproved: boolean;
  countsByStatus: Array<{ status: TrainerLabelView; count: number }>;
};

export type TrainerSessionDetailView = {
  key: string;
  status: TrainerLabelView;
  purpose: TrainerLabelView;
  profileName: string;
  operatorApproved: boolean;
  approvedBy: string;
  approvedAt: string | null;
  readyForDecisions: boolean;
  prescreen: TrainerPrescreenSummaryView;
  comparisonsTotal: number;
  comparisonsCompleted: number;
  comparisonsPending: number;
  nextComparison: TrainerComparisonView | null;
  appliedReview: TrainerAppliedReviewView | null;
  capabilities: TrainerCapabilitiesView;
  /** Null for a member: provider configuration is an administrative concern. */
  judge: TrainerJudgeView | null;
  floorScore: number | null;
  targetPerUser: number | null;
  /** Empty for a member; the authoring block is administrator-only. */
  pairs: TrainerPairView[];
};

export type TrainerAppliedReviewView = {
  profileName: string;
  winningVariantLabel: string | null;
  review: TrainerLabelView;
  appliedAt: string | null;
  weights: TrainerWeightView[];
  winCounts: Array<{ variant: string; wins: number }>;
};

/** snake_case / kebab-case wire key → readable sentence-case label. */
export function humanizeTrainerKey(value: string | null | undefined): string {
  const cleaned = (value ?? '').replace(/[_-]+/g, ' ').trim();
  if (!cleaned) {
    return 'Unknown';
  }
  return cleaned.charAt(0).toUpperCase() + cleaned.slice(1);
}

/** `Jul 9, 2026, 10:22 PM PT` in the given display zone, or null for a missing/bad instant. */
export function formatTrainerTimestamp(
  iso: string | null | undefined,
  timeZone: string | undefined
): string | null {
  return formatInstant(iso, timeZone, { withYear: true }) || null;
}

const runStatusViews: Record<string, TrainerLabelView> = {
  generating: { label: 'Generating variants', tone: 'info' },
  prescreening: { label: 'Prescreening', tone: 'info' },
  ready: { label: 'Ready for review', tone: 'warning' },
  in_progress: { label: 'In progress', tone: 'info' },
  completed: { label: 'Completed', tone: 'accent' },
  applied: { label: 'Applied', tone: 'success' },
  discarded: { label: 'Discarded', tone: 'neutral' },
};

const reviewStatusViews: Record<string, TrainerLabelView> = {
  pending_admin_review: { label: 'Pending admin review', tone: 'warning' },
  accepted_by_admin: { label: 'Accepted by admin', tone: 'success' },
  rejected_by_admin: { label: 'Rejected by admin', tone: 'danger' },
};

const triggerViews: Record<string, TrainerLabelView> = {
  scheduled: { label: 'Scheduled', tone: 'info' },
  manual: { label: 'Manual', tone: 'neutral' },
};

const auditEventViews: Record<string, TrainerLabelView> = {
  preferences_applied: { label: 'Preferences applied', tone: 'success' },
  scheduled_recenter_created: { label: 'Recenter scheduled', tone: 'info' },
};

const purposeViews: Record<string, TrainerLabelView> = {
  initial_calibration: { label: 'Initial calibration', tone: 'accent' },
  recentering: { label: 'Re-centering', tone: 'info' },
};

const prescreenViews: Record<string, TrainerLabelView> = {
  pending: { label: 'Prescreen pending', tone: 'warning' },
  passed: { label: 'Prescreen passed', tone: 'success' },
  failed: { label: 'Prescreen failed', tone: 'danger' },
  excluded: { label: 'Excluded', tone: 'danger' },
};

const choiceViews: Record<string, TrainerLabelView> = {
  a: { label: 'Chose A', tone: 'success' },
  b: { label: 'Chose B', tone: 'success' },
  neither: { label: 'Chose neither', tone: 'neutral' },
};

function labelView(
  value: string | null | undefined,
  table: Record<string, TrainerLabelView>
): TrainerLabelView | null {
  if (!value) {
    return null;
  }
  return table[value] ?? { label: humanizeTrainerKey(value), tone: 'neutral' };
}

function profileName(name: string | null | undefined): string {
  return name?.trim() || 'Context profile';
}

export function mapTrainerRecenterRun(run: TrainerRecenterRunPayload): TrainerRunView {
  return {
    key: run.session_id,
    profileName: profileName(run.context_profile_name),
    trigger: labelView(run.trigger, triggerViews) ?? { label: 'Unknown', tone: 'neutral' },
    status: labelView(run.status, runStatusViews) ?? { label: 'Unknown', tone: 'neutral' },
    review: labelView(run.review_status, reviewStatusViews),
    createdAt: run.created_at,
    appliedAt: run.applied_at,
    isFollowUp: Boolean(run.source_session_id),
  };
}

export function mapTrainerRecenterRuns(response: TrainerRecenterRunsResponse): TrainerRunView[] {
  return (response.runs ?? []).map(mapTrainerRecenterRun);
}

function mapWeights(
  weights: Record<string, number> | undefined,
  deltas: Record<string, number> | undefined
): TrainerWeightView[] {
  const source = weights ?? {};
  const deltaSource = deltas ?? {};
  return Object.entries(source)
    .map(([sourceKey, weight]) => {
      const numericWeight = Number(weight);
      const safeWeight = Number.isFinite(numericWeight) ? numericWeight : 0;
      const rawDelta = deltaSource[sourceKey];
      const numericDelta =
        typeof rawDelta === 'number' && Number.isFinite(rawDelta) ? rawDelta : null;
      return {
        source: humanizeTrainerKey(sourceKey),
        weightPercent: Math.min(100, Math.max(0, safeWeight)),
        weightLabel: `${safeWeight}%`,
        deltaLabel:
          numericDelta === null ? null : `${numericDelta > 0 ? '+' : ''}${numericDelta} pts`,
        deltaTone:
          numericDelta === null || numericDelta === 0
            ? ('neutral' as const)
            : numericDelta > 0
              ? ('success' as const)
              : ('danger' as const),
      };
    })
    .sort((a, b) => b.weightPercent - a.weightPercent);
}

export function mapTrainerAuditEvent(
  event: TrainerAuditEventPayload,
  index: number
): TrainerAuditEventView {
  const intervalDays = event.details?.interval_days;
  const winningVariantKey = event.details?.winning_variant_key;
  return {
    key: `${event.event_type}:${event.recorded_at}:${event.context_profile_id}:${index}`,
    profileName: profileName(event.context_profile_name),
    event: labelView(event.event_type, auditEventViews) ?? { label: 'Unknown', tone: 'neutral' },
    review: labelView(event.review_status, reviewStatusViews),
    recordedAt: event.recorded_at,
    summary: event.summary?.trim() || 'Trainer event recorded.',
    winningVariantLabel: winningVariantKey ? humanizeTrainerKey(winningVariantKey) : null,
    cadenceLabel:
      typeof intervalDays === 'number' && intervalDays > 0
        ? `Runs every ${intervalDays} ${intervalDays === 1 ? 'day' : 'days'}`
        : null,
    weights: mapWeights(event.details?.data_source_weights, event.details?.weight_deltas),
  };
}

export function mapTrainerAuditTrail(response: TrainerAuditTrailResponse): TrainerAuditEventView[] {
  return (response.events ?? []).map(mapTrainerAuditEvent);
}

function mapCandidate(candidate: TrainerCandidatePayload | undefined): TrainerCandidateView {
  const variantKey = candidate?.variant_key?.trim();
  return {
    subject: candidate?.subject?.trim() || 'No subject',
    body: candidate?.body?.trim() || 'No body',
    variantLabel: variantKey ? humanizeTrainerKey(variantKey) : null,
  };
}

export function mapTrainerComparison(
  comparison: TrainerComparisonPayload | null
): TrainerComparisonView | null {
  if (!comparison) {
    return null;
  }
  // PRESENTATION ORDER IS THE OPERATOR'S VIEW. ``presentation_order_swapped``
  // records that the pair was shown reversed, so the left card is wire
  // candidate_b. The view keeps that fact explicit rather than silently
  // re-labelling, because a swap that reads as a choice is how a training
  // decision gets attributed to the wrong variant.
  const swapped = Boolean(comparison.presentation_order_swapped);
  return {
    key: comparison.id,
    left: mapCandidate(swapped ? comparison.candidate_b : comparison.candidate_a),
    right: mapCandidate(swapped ? comparison.candidate_a : comparison.candidate_b),
    swapped,
    choice: comparison.choice,
    editText: comparison.edit_text ?? '',
    prescreen: labelView(comparison.prescreen_status, prescreenViews) ?? {
      label: 'Prescreen pending',
      tone: 'warning',
    },
  };
}

export function mapChoiceLabel(choice: string | null): TrainerLabelView | null {
  return labelView(choice, choiceViews);
}

function mapPrescreenSummary(
  summary: TrainerPrescreenSummaryPayload | undefined
): TrainerPrescreenSummaryView {
  const counts = summary?.counts_by_status ?? {};
  return {
    passed: summary?.passed_comparisons ?? 0,
    target: summary?.target_comparisons_per_user ?? 0,
    meetsTarget: Boolean(summary?.meets_target),
    operatorApproved: Boolean(summary?.operator_approved),
    countsByStatus: Object.entries(counts).map(([status, count]) => ({
      status: labelView(status, prescreenViews) ?? { label: humanizeTrainerKey(status), tone: 'neutral' },
      count,
    })),
  };
}

function mapAppliedReview(
  review: TrainerAppliedWeightsReviewPayload | null
): TrainerAppliedReviewView | null {
  if (!review) {
    return null;
  }
  return {
    profileName: profileName(review.context_profile_name),
    winningVariantLabel: review.winning_variant_key
      ? humanizeTrainerKey(review.winning_variant_key)
      : null,
    review: labelView(review.review_status, reviewStatusViews) ?? {
      label: humanizeTrainerKey(review.review_status),
      tone: 'neutral',
    },
    appliedAt: review.applied_at,
    weights: mapWeights(review.data_source_weights, undefined),
    winCounts: Object.entries(review.variant_win_counts ?? {}).map(([variant, wins]) => ({
      variant: humanizeTrainerKey(variant),
      wins,
    })),
  };
}

export function mapTrainerSessionDetail(
  detail: TrainerSessionDetailResponse
): TrainerSessionDetailView {
  return {
    key: detail.id,
    status: labelView(detail.status, runStatusViews) ?? { label: 'Unknown', tone: 'neutral' },
    purpose: labelView(detail.purpose, purposeViews) ?? { label: 'Unknown', tone: 'neutral' },
    profileName: profileName(detail.context_profile_name),
    operatorApproved: Boolean(detail.operator_approved),
    approvedBy: detail.operator_approved_by?.trim() || '',
    approvedAt: detail.operator_approved_at ?? null,
    readyForDecisions: Boolean(detail.ready_for_decisions),
    prescreen: mapPrescreenSummary(detail.prescreen_summary),
    comparisonsTotal: detail.comparisons_total ?? 0,
    comparisonsCompleted: detail.comparisons_completed ?? 0,
    comparisonsPending: detail.comparisons_pending ?? 0,
    nextComparison: mapTrainerComparison(detail.next_comparison),
    appliedReview: mapAppliedReview(detail.applied_weights_review),
    capabilities: mapTrainerCapabilities(detail.capabilities),
    judge: detail.judge ? mapTrainerJudge(detail.judge) : null,
    floorScore: typeof detail.prescreen_floor_score === 'number' ? detail.prescreen_floor_score : null,
    targetPerUser:
      typeof detail.target_comparisons_per_user === 'number'
        ? detail.target_comparisons_per_user
        : null,
    pairs: (detail.pairs ?? []).map(mapTrainerPair),
  };
}

export function mapTrainerSessionRow(row: TrainerSessionListRowPayload): TrainerSessionRowView {
  return {
    key: row.id,
    profileName: profileName(row.context_profile_name),
    status: labelView(row.status, runStatusViews) ?? { label: 'Unknown', tone: 'neutral' },
    purpose: labelView(row.purpose, purposeViews) ?? { label: 'Unknown', tone: 'neutral' },
    operatorApproved: Boolean(row.operator_approved),
    comparisonsTotal: row.comparisons_total ?? 0,
    comparisonsCompleted: row.comparisons_completed ?? 0,
    comparisonsPending: row.comparisons_pending ?? 0,
    comparisonsPassed: row.comparisons_passed ?? 0,
    prescreenTarget: row.prescreen_target ?? 0,
    createdAt: row.created_at,
  };
}

export function mapTrainerSessionList(response: TrainerSessionListResponse): TrainerSessionRowView[] {
  return (response.sessions ?? []).map(mapTrainerSessionRow);
}

export function mapTrainerCapabilities(
  payload: TrainerCapabilitiesPayload | undefined
): TrainerCapabilitiesView {
  return {
    role: payload?.role ?? '',
    canAuthor: Boolean(payload?.can_author),
    canPrescreen: Boolean(payload?.can_prescreen),
    canApprove: Boolean(payload?.can_approve),
    canDecide: Boolean(payload?.can_decide),
    canApply: Boolean(payload?.can_apply),
    canReview: Boolean(payload?.can_review),
  };
}

export function mapTrainerJudge(judge: TrainerJudgePayload | undefined): TrainerJudgeView {
  const provider = judge?.provider?.trim() || null;
  const model = judge?.model?.trim() || null;
  return {
    available: Boolean(judge?.available),
    reasonCode: judge?.reason_code ?? '',
    reason: judge?.reason?.trim() || '',
    provider,
    model,
    modelLabel: provider && model ? `${provider} · ${model}` : null,
  };
}

export function mapTrainerPair(pair: TrainerPairPayload): TrainerPairView {
  return {
    key: pair.id,
    assignee: pair.assigned_to?.trim() || 'Unassigned',
    prescreen:
      labelView(pair.prescreen_status, prescreenViews) ?? {
        label: humanizeTrainerKey(pair.prescreen_status),
        tone: 'warning',
      },
    choice: mapChoiceLabel(pair.choice ?? null),
    scoreA: typeof pair.score_a === 'number' ? pair.score_a : null,
    scoreB: typeof pair.score_b === 'number' ? pair.score_b : null,
    judgeRefusal: pair.judge_refusal?.trim() || '',
    createdAt: pair.created_at,
    completedAt: pair.completed_at,
  };
}

export function mapTrainerSessionsOverview(
  response: TrainerSessionListResponse
): TrainerSessionsOverviewView {
  return {
    rows: mapTrainerSessionList(response),
    scope: response.scope === 'organization' ? 'organization' : 'assigned',
    capabilities: mapTrainerCapabilities(response.capabilities),
    judge: mapTrainerJudge(response.judge),
  };
}

export function mapTrainerProfileOptions(
  payload: Array<TrainerProfileOptionPayload> | { results?: TrainerProfileOptionPayload[] }
): TrainerProfileOptionView[] {
  const rows = Array.isArray(payload) ? payload : payload?.results ?? [];
  return rows.map(row => ({
    id: row.id,
    name: row.name?.trim() || 'Context profile',
    profileType: humanizeTrainerKey(row.profile_type),
    isActive: Boolean(row.is_active),
  }));
}
