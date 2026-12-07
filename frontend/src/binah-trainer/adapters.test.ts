import { describe, expect, it } from 'vitest';

import {
  formatTrainerTimestamp,
  humanizeTrainerKey,
  mapTrainerAuditTrail,
  mapTrainerComparison,
  mapTrainerRecenterRuns,
  mapTrainerSessionDetail,
  mapTrainerSessionList,
} from './adapters';
import type { TrainerAuditEventPayload, TrainerRecenterRunPayload } from './contracts';
import {
  auditTrailPayload,
  recenterRunsPayload,
  sessionDetailPayload,
  sessionListPayload,
} from './testFixtures';

const baseRun: TrainerRecenterRunPayload = {
  session_id: '7c1f5e0a-1f0f-4a3f-9a44-6a1b3f6f2a01',
  context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
  context_profile_name: 'Outbound messaging profile',
  trigger: 'scheduled',
  status: 'ready',
  review_status: 'pending_admin_review',
  source_session_id: '0d9f2b34-5c6d-4e7f-8a9b-0c1d2e3f4a5b',
  created_at: '2026-07-16T07:00:00.000Z',
  applied_at: null,
};

const baseEvent: TrainerAuditEventPayload = {
  context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
  context_profile_name: 'Outbound messaging profile',
  event_type: 'preferences_applied',
  session_id: '9e2d7c4b-3a2b-4c5d-8e9f-1a2b3c4d5e6f',
  recorded_at: '2026-07-09T18:22:00.000Z',
  review_status: 'accepted_by_admin',
  summary: 'Trainer preferences applied — winning variant "Company story heavy".',
  details: {
    winning_variant_key: 'company_story_heavy',
    data_source_weights: { company_research: 50, playbook_examples: 30, win_stories: 20 },
    weight_deltas: { company_research: -30, playbook_examples: 18, win_stories: 12 },
    source_session_id: null,
    recenter_session_id: null,
    interval_days: null,
  },
};

describe('mapTrainerRecenterRuns', () => {
  it('maps a scheduled pending run to readable labels', () => {
    const [view] = mapTrainerRecenterRuns({ runs: [baseRun], count: 1 });

    expect(view).toBeDefined();
    expect(view!.profileName).toBe('Outbound messaging profile');
    expect(view!.trigger).toEqual({ label: 'Scheduled', tone: 'info' });
    expect(view!.status).toEqual({ label: 'Ready for review', tone: 'warning' });
    expect(view!.review).toEqual({ label: 'Pending admin review', tone: 'warning' });
    expect(view!.createdAt).toBe('2026-07-16T07:00:00.000Z');
    expect(view!.appliedAt).toBeNull();
    expect(view!.isFollowUp).toBe(true);
  });

  it('maps a manual applied run with an applied timestamp', () => {
    const [view] = mapTrainerRecenterRuns({
      runs: [
        {
          ...baseRun,
          trigger: 'manual',
          status: 'applied',
          review_status: 'accepted_by_admin',
          source_session_id: null,
          applied_at: '2026-07-09T18:22:00.000Z',
        },
      ],
      count: 1,
    });

    expect(view!.trigger).toEqual({ label: 'Manual', tone: 'neutral' });
    expect(view!.status).toEqual({ label: 'Applied', tone: 'success' });
    expect(view!.review).toEqual({ label: 'Accepted by admin', tone: 'success' });
    expect(view!.appliedAt).toBe('2026-07-09T18:22:00.000Z');
    expect(view!.isFollowUp).toBe(false);
  });

  it('humanizes unknown statuses instead of leaking snake_case', () => {
    const [view] = mapTrainerRecenterRuns({
      runs: [{ ...baseRun, status: 'some_new_status', review_status: 'escalated_to_owner' }],
      count: 1,
    });

    expect(view!.status).toEqual({ label: 'Some new status', tone: 'neutral' });
    expect(view!.review).toEqual({ label: 'Escalated to owner', tone: 'neutral' });
    expect(view!.status.label).not.toMatch(/_/);
    expect(view!.review!.label).not.toMatch(/_/);
  });

  it('falls back safely on a missing profile name and keeps the raw timestamp', () => {
    const [view] = mapTrainerRecenterRuns({
      runs: [{ ...baseRun, context_profile_name: '', created_at: 'not-a-date' }],
      count: 1,
    });

    expect(view!.profileName).toBe('Context profile');
    expect(view!.createdAt).toBe('not-a-date');
    expect(view).not.toHaveProperty('createdAtLabel');
  });

  it('tolerates a missing runs array rather than throwing', () => {
    expect(mapTrainerRecenterRuns({ runs: [], count: 0 })).toEqual([]);
    expect(
      mapTrainerRecenterRuns({ count: 0 } as unknown as { runs: []; count: number })
    ).toEqual([]);
  });
});

describe('mapTrainerAuditTrail', () => {
  it('maps preference-apply events with readable weights and deltas', () => {
    const [view] = mapTrainerAuditTrail({ events: [baseEvent], count: 1 });

    expect(view).toBeDefined();
    expect(view!.event).toEqual({ label: 'Preferences applied', tone: 'success' });
    expect(view!.review).toEqual({ label: 'Accepted by admin', tone: 'success' });
    expect(view!.winningVariantLabel).toBe('Company story heavy');
    expect(view!.cadenceLabel).toBeNull();
    expect(view!.recordedAt).toBe('2026-07-09T18:22:00.000Z');
    expect(view).not.toHaveProperty('recordedAtLabel');
    expect(view!.weights).toEqual([
      {
        source: 'Company research',
        weightPercent: 50,
        weightLabel: '50%',
        deltaLabel: '-30 pts',
        deltaTone: 'danger',
      },
      {
        source: 'Playbook examples',
        weightPercent: 30,
        weightLabel: '30%',
        deltaLabel: '+18 pts',
        deltaTone: 'success',
      },
      {
        source: 'Win stories',
        weightPercent: 20,
        weightLabel: '20%',
        deltaLabel: '+12 pts',
        deltaTone: 'success',
      },
    ]);
  });

  it('sorts weights descending and clamps out-of-range percentages', () => {
    const [view] = mapTrainerAuditTrail({
      events: [
        {
          ...baseEvent,
          details: {
            data_source_weights: { a: 140, b: -5, c: 60 },
            weight_deltas: {},
          },
        },
      ],
      count: 1,
    });

    expect(view!.weights.map(weight => weight.weightPercent)).toEqual([100, 60, 0]);
    expect(view!.weights[0]!.deltaLabel).toBeNull();
    expect(view!.weights[0]!.deltaTone).toBe('neutral');
  });

  it('builds a cadence label for a scheduled recenter event', () => {
    const [view] = mapTrainerAuditTrail({
      events: [
        {
          ...baseEvent,
          event_type: 'scheduled_recenter_created',
          details: { interval_days: 14, data_source_weights: {}, weight_deltas: {} },
        },
      ],
      count: 1,
    });

    expect(view!.event).toEqual({ label: 'Recenter scheduled', tone: 'info' });
    expect(view!.cadenceLabel).toBe('Runs every 14 days');
  });

  it('singularizes a one-day cadence', () => {
    const [view] = mapTrainerAuditTrail({
      events: [
        {
          ...baseEvent,
          event_type: 'scheduled_recenter_created',
          details: { interval_days: 1, data_source_weights: {}, weight_deltas: {} },
        },
      ],
      count: 1,
    });

    expect(view!.cadenceLabel).toBe('Runs every 1 day');
  });

  it('substitutes a default sentence for an empty summary', () => {
    const [view] = mapTrainerAuditTrail({
      events: [{ ...baseEvent, summary: '   ' }],
      count: 1,
    });

    expect(view!.summary).toBe('Trainer event recorded.');
  });

  it('gives each event a distinct list key', () => {
    const response = auditTrailPayload();
    const views = mapTrainerAuditTrail(response);

    expect(new Set(views.map(view => view.key)).size).toBe(views.length);
  });
});

describe('mapTrainerSessionList', () => {
  it('maps a session row with readable status and purpose', () => {
    const [view] = mapTrainerSessionList(sessionListPayload());

    expect(view!.profileName).toBe('Outbound messaging profile');
    expect(view!.status).toEqual({ label: 'Ready for review', tone: 'warning' });
    expect(view!.purpose).toEqual({ label: 'Initial calibration', tone: 'accent' });
    expect(view!.comparisonsPending).toBe(2);
    expect(view!.operatorApproved).toBe(true);
  });
});

describe('mapTrainerSessionDetail', () => {
  it('maps the next pair, prescreen summary and counts', () => {
    const view = mapTrainerSessionDetail(sessionDetailPayload());

    expect(view.profileName).toBe('Outbound messaging profile');
    expect(view.comparisonsTotal).toBe(3);
    expect(view.prescreen.passed).toBe(3);
    expect(view.prescreen.countsByStatus).toContainEqual({
      status: { label: 'Prescreen passed', tone: 'success' },
      count: 3,
    });
    expect(view.nextComparison!.left.subject).toBe('Your Q3 rollout');
    expect(view.nextComparison!.prescreen).toEqual({
      label: 'Prescreen passed',
      tone: 'success',
    });
  });

  it('reports no pair when the backend offers none', () => {
    const view = mapTrainerSessionDetail({
      ...sessionDetailPayload(),
      next_comparison: null,
    });

    expect(view.nextComparison).toBeNull();
  });

  it('maps the applied weights review when the session is applied', () => {
    const view = mapTrainerSessionDetail(sessionDetailPayload({ applied: true }));

    expect(view.appliedReview).not.toBeNull();
    expect(view.appliedReview!.winningVariantLabel).toBe('Company story heavy');
    expect(view.appliedReview!.review).toEqual({
      label: 'Pending admin review',
      tone: 'warning',
    });
    expect(view.appliedReview!.weights[0]!.weightPercent).toBe(80);
  });
});

describe('presentation order', () => {
  it('shows candidate_a on the left when the pair was not swapped', () => {
    const view = mapTrainerComparison(sessionDetailPayload().next_comparison)!;

    expect(view.swapped).toBe(false);
    expect(view.left.subject).toBe('Your Q3 rollout');
    expect(view.left.variantLabel).toBe('Company story heavy');
    expect(view.right.subject).toBe('Quick question');
  });

  it('shows candidate_b on the left when the pair was swapped, and says so', () => {
    const view = mapTrainerComparison(
      sessionDetailPayload({ swapped: true }).next_comparison
    )!;

    expect(view.swapped).toBe(true);
    expect(view.left.subject).toBe('Quick question');
    expect(view.right.subject).toBe('Your Q3 rollout');
  });

  it('returns null for a null comparison', () => {
    expect(mapTrainerComparison(null)).toBeNull();
  });
});

describe('formatTrainerTimestamp', () => {
  it('formats in the named zone with its label', () => {
    // 05:22Z on Jul 10 is 10:22 PM on Jul 9 in Los Angeles.
    expect(formatTrainerTimestamp('2026-07-10T05:22:00.000Z', 'America/Los_Angeles')).toBe(
      'Jul 9, 2026, 10:22 PM PT'
    );
  });

  it('answers null for a missing or unparseable instant', () => {
    expect(formatTrainerTimestamp(null, 'America/Los_Angeles')).toBeNull();
    expect(formatTrainerTimestamp('not-a-date', 'America/Los_Angeles')).toBeNull();
  });
});

describe('humanizeTrainerKey', () => {
  it('turns snake_case into sentence case, capitalizing only the first word', () => {
    // The frontend humanizer is deliberately dumber than the backend's
    // ``_humanize_key`` (which title-cases every word and spells LinkedIn): it
    // renders an UNKNOWN key, so it must not pretend to know the vocabulary.
    expect(humanizeTrainerKey('company_research')).toBe('Company research');
    expect(humanizeTrainerKey('linkedin_data')).toBe('Linkedin data');
  });

  it('answers Unknown for an empty key', () => {
    expect(humanizeTrainerKey('')).toBe('Unknown');
    expect(humanizeTrainerKey(null)).toBe('Unknown');
  });
});

describe('fixtures', () => {
  it('every fixture payload maps without throwing', () => {
    expect(mapTrainerRecenterRuns(recenterRunsPayload())).toHaveLength(2);
    expect(mapTrainerAuditTrail(auditTrailPayload())).toHaveLength(2);
    expect(mapTrainerSessionList(sessionListPayload())).toHaveLength(1);
    expect(mapTrainerSessionDetail(sessionDetailPayload())).toBeTruthy();
  });
});
