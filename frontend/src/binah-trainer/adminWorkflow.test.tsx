/**
 * The authoring panel: the path that takes a workspace from "no session" to "a
 * member has a scored pair to decide".
 *
 * Rendered from the screen's own DEFAULT entrypoint, so these cases also prove
 * the panel needs no host provider. Every request is mocked at the wire, and the
 * assertions are about what the panel SENDS: no score, no prescreen status, no
 * choice, no approval value — the four things the backend refuses.
 */

import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { testMswServer } from '@/tests/setup';
import TrainerScreenEntrypoint, { getTrainerQueryClient } from './index';
import {
  auditTrailPayload,
  CONTEXT_PROFILES_URL,
  contextProfilesPayload,
  judgeMissing,
  judgeReady,
  memberCapabilities,
  pairPayload,
  PAIR_ID,
  recenterRunsPayload,
  SESSION_ID,
  sessionDetailPayload,
  sessionListPayload,
  TRAINER_API_ROOT,
} from './testFixtures';
import type { TrainerSessionWorkflowResponse } from './contracts';

const NEW_SESSION_ID = 'dddddddd-4444-4444-8444-444444444444';

function workflowPayload(
  sessionId = SESSION_ID,
  overrides: Partial<TrainerSessionWorkflowResponse> = {}
): TrainerSessionWorkflowResponse {
  return {
    id: sessionId,
    status: 'generating',
    purpose: 'initial_calibration',
    context_profile_id: '4be8a0aa-8d0f-4a5c-9d61-2f6f0d3c9b10',
    context_profile_name: 'Outbound messaging profile',
    context_profile_slug: 'outbound-messaging-profile',
    operator_approved: false,
    operator_approved_at: null,
    operator_approved_by: '',
    prescreen_summary: {
      target_comparisons_per_user: 1,
      passed_comparisons: 0,
      counts_by_status: { pending: 1, passed: 0, failed: 0, excluded: 0 },
      meets_target: false,
      operator_approved: false,
    },
    prescreen_floor_score: 60,
    target_comparisons_per_user: 1,
    weighting_variants: [],
    ready_for_decisions: false,
    judge: judgeReady(),
    pairs: [],
    created_at: '2026-07-16T07:00:00.000Z',
    ...overrides,
  };
}

function baseHandlers(detail = sessionDetailPayload()) {
  return [
    http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () => HttpResponse.json(recenterRunsPayload())),
    http.get(`${TRAINER_API_ROOT}/audit-trail/`, () => HttpResponse.json(auditTrailPayload())),
    http.get(CONTEXT_PROFILES_URL, () => HttpResponse.json(contextProfilesPayload())),
    http.get(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/`, () => HttpResponse.json(detail)),
  ];
}

function renderScreen() {
  return render(<TrainerScreenEntrypoint />);
}

function clearCookies() {
  for (const part of document.cookie.split(';')) {
    const name = part.split('=')[0]?.trim();
    if (name) document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
  }
}

beforeEach(() => {
  clearCookies();
  getTrainerQueryClient().clear();
});
afterEach(() => {
  clearCookies();
  testMswServer.resetHandlers();
});

describe('TrainerAdminPanel authoring', () => {
  it('creates a session against the profile the administrator chose', async () => {
    const posted: unknown[] = [];
    testMswServer.use(
      ...baseHandlers(),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ pending: 0 }))
      ),
      http.post(`${TRAINER_API_ROOT}/sessions/create/`, async ({ request }) => {
        posted.push(await request.json());
        return HttpResponse.json(workflowPayload(NEW_SESSION_ID), { status: 201 });
      })
    );
    const user = userEvent.setup();
    renderScreen();

    const panel = await screen.findByRole('region', { name: 'Session setup' });
    await user.click(await within(panel).findByRole('combobox', { name: 'Context profile' }));
    await user.click(await screen.findByRole('option', { name: /Renewals motion/ }));
    await user.click(within(panel).getByRole('button', { name: 'Create session' }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({
      context_profile_id: '5cf9b1bb-9e10-4b6d-8e72-3f7a1e4d0c21',
      target_comparisons_per_user: 1,
      prescreen_floor_score: 60,
    });
  });

  it('offers the profile-creating path when the workspace has none', async () => {
    let createdProfile: unknown = null;
    testMswServer.use(
      // Order matters: the first matching handler wins, so the empty profile
      // list is registered BEFORE the shared one.
      http.get(CONTEXT_PROFILES_URL, () => HttpResponse.json([])),
      ...baseHandlers(),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json({
          sessions: [],
          count: 0,
          scope: 'organization',
          capabilities: sessionListPayload().capabilities,
          judge: judgeReady(),
        })
      ),
      http.post(CONTEXT_PROFILES_URL, async ({ request }) => {
        createdProfile = await request.json();
        return HttpResponse.json(
          {
            id: 'eeeeeeee-5555-4555-8555-555555555555',
            name: 'Outbound messaging profile',
            profile_type: 'general',
            is_active: true,
          },
          { status: 201 }
        );
      })
    );
    const user = userEvent.setup();
    renderScreen();

    const firstProfile = await screen.findByRole('group', { name: 'Create the first context profile' });
    await user.type(within(firstProfile).getByLabelText(/Profile name/), 'Outbound messaging profile');
    await user.click(within(firstProfile).getByRole('button', { name: 'Create profile' }));

    await waitFor(() => expect(createdProfile).not.toBeNull());
    expect(createdProfile).toEqual({
      name: 'Outbound messaging profile',
      slug: 'outbound-messaging-profile',
      profile_type: 'general',
    });
  });

  it('imports a pair with no score in the request', async () => {
    const posted: unknown[] = [];
    testMswServer.use(
      ...baseHandlers(sessionDetailPayload({ pairs: [] })),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ pending: 0 }))
      ),
      http.post(
        `${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/`,
        async ({ request }) => {
          posted.push(await request.json());
          return HttpResponse.json(
            workflowPayload(SESSION_ID, { pairs: [pairPayload()] }),
            { status: 201 }
          );
        }
      )
    );
    const user = userEvent.setup();
    renderScreen();

    const addPair = await screen.findByLabelText('Add a pair');
    await user.type(
      within(addPair).getByLabelText(/Assign to/),
      'member@example.test'
    );
    const candidateA = within(addPair).getByRole('group', { name: 'Candidate A' });
    const candidateB = within(addPair).getByRole('group', { name: 'Candidate B' });
    await user.type(within(candidateA).getByLabelText('Subject'), 'Your Q3 rollout');
    await user.type(
      within(candidateA).getByLabelText('Candidate A body'),
      'Saw the warehouse go live.'
    );
    await user.type(within(candidateB).getByLabelText('Subject'), 'Quick question');
    await user.type(
      within(candidateB).getByLabelText('Candidate B body'),
      'Ten minutes this week?'
    );
    await user.click(within(addPair).getByRole('button', { name: 'Add pair' }));

    await waitFor(() => expect(posted).toHaveLength(1));
    const body = posted[0] as { comparisons: Array<Record<string, unknown>> };
    expect(body.comparisons).toHaveLength(1);
    expect(body.comparisons[0]).toMatchObject({
      assigned_to: 'member@example.test',
      subject_a: 'Your Q3 rollout',
      body_a: 'Saw the warehouse go live.',
      subject_b: 'Quick question',
      body_b: 'Ten minutes this week?',
    });
    // The four things the server refuses are absent from what the client sends.
    for (const forbidden of ['overall_score', 'scores', 'prescreen_status', 'choice']) {
      expect(body.comparisons[0]).not.toHaveProperty(forbidden);
    }
  });

  it('refuses to add a pair that has no text on one side', async () => {
    let posted = 0;
    testMswServer.use(
      ...baseHandlers(sessionDetailPayload({ pairs: [] })),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ pending: 0 }))
      ),
      http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/`, () => {
        posted += 1;
        return HttpResponse.json(workflowPayload(), { status: 201 });
      })
    );
    const user = userEvent.setup();
    renderScreen();

    const addPair = await screen.findByLabelText('Add a pair');
    await user.type(
      within(within(addPair).getByRole('group', { name: 'Candidate A' })).getByLabelText(
        'Candidate A body'
      ),
      'Only one side is written.'
    );
    await user.click(within(addPair).getByRole('button', { name: 'Add pair' }));

    expect(
      await screen.findByText(/Both candidates need a subject or a body/)
    ).toBeInTheDocument();
    expect(posted).toBe(0);
  });

  it('says plainly that pairs cannot be scored without a workspace model', async () => {
    testMswServer.use(
      ...baseHandlers(sessionDetailPayload({ pairs: [pairPayload({ prescreen_status: 'pending', score_a: null, score_b: null })] })),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ capabilities: sessionListPayload().capabilities, judge: judgeMissing() }))
      ),
      http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/prescreen/`, () =>
        HttpResponse.json(
          {
            error: 'judge_unavailable',
            judge: judgeMissing(),
            prescreen_summary: sessionDetailPayload().prescreen_summary,
          },
          { status: 409 }
        )
      )
    );
    const user = userEvent.setup();
    renderScreen();

    const panel = await screen.findByRole('region', { name: 'Session setup' });
    expect(within(panel).getByText('No model configured')).toBeInTheDocument();
    expect(within(panel).getByText(/The trainer's model is not configured/)).toBeInTheDocument();

    await user.click(await within(panel).findByRole('button', { name: 'Run pre-screen' }));

    // The refusal names the missing setting, not a generic failure code. Asserted
    // on the alert box: the same sentence is also the state line above it.
    const alert = await within(panel).findByRole('alert');
    await waitFor(() =>
      expect(within(alert).getByText(/The trainer's model is not configured/)).toBeInTheDocument()
    );
  });

  it('runs the pre-screen and shows the scores it recorded', async () => {
    let prescreened = false;
    testMswServer.use(
      http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () => HttpResponse.json(recenterRunsPayload())),
      http.get(`${TRAINER_API_ROOT}/audit-trail/`, () => HttpResponse.json(auditTrailPayload())),
      http.get(CONTEXT_PROFILES_URL, () => HttpResponse.json(contextProfilesPayload())),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ pending: 0 }))
      ),
      http.get(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/`, () =>
        HttpResponse.json(
          sessionDetailPayload({
            pairs: prescreened
              ? [pairPayload()]
              : [pairPayload({ prescreen_status: 'pending', score_a: null, score_b: null })],
            readyForDecisions: prescreened,
          })
        )
      ),
      http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/prescreen/`, () => {
        prescreened = true;
        return HttpResponse.json(workflowPayload(SESSION_ID, { pairs: [pairPayload()] }));
      })
    );
    const user = userEvent.setup();
    renderScreen();

    const panel = await screen.findByRole('region', { name: 'Session setup' });
    await user.click(await within(panel).findByRole('button', { name: 'Run pre-screen' }));

    const table = await within(panel).findByLabelText('Imported pairs');
    await waitFor(() => expect(within(table).getByText('85')).toBeInTheDocument());
    expect(within(table).getByText('72')).toBeInTheDocument();
    expect(within(table).getByText('Prescreen passed')).toBeInTheDocument();
  });

  it('records the operator approval once, and stops offering it afterwards', async () => {
    let approvals = 0;
    let approvedAtPayload = sessionDetailPayload({ operatorApproved: false, pairs: [pairPayload()] });
    testMswServer.use(
      http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () => HttpResponse.json(recenterRunsPayload())),
      http.get(`${TRAINER_API_ROOT}/audit-trail/`, () => HttpResponse.json(auditTrailPayload())),
      http.get(CONTEXT_PROFILES_URL, () => HttpResponse.json(contextProfilesPayload())),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ pending: 0 }))
      ),
      http.get(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/`, () =>
        HttpResponse.json(approvedAtPayload)
      ),
      http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/approve/`, () => {
        approvals += 1;
        approvedAtPayload = sessionDetailPayload({ pairs: [pairPayload()] });
        return HttpResponse.json(workflowPayload(SESSION_ID, { operator_approved: true }));
      })
    );
    const user = userEvent.setup();
    renderScreen();

    const panel = await screen.findByRole('region', { name: 'Session setup' });
    await user.click(await within(panel).findByRole('button', { name: 'Approve for review' }));

    await waitFor(() => expect(approvals).toBe(1));
    await waitFor(() =>
      expect(within(panel).getByRole('button', { name: 'Approved' })).toBeDisabled()
    );
  });

  it('shows nothing to author for a member', async () => {
    testMswServer.use(
      ...baseHandlers(sessionDetailPayload({ capabilities: memberCapabilities() })),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ capabilities: memberCapabilities() }))
      )
    );
    renderScreen();

    // The calibration panel still renders for a member; the authoring panel does
    // not, because the server would refuse every action in it.
    expect(await screen.findByRole('region', { name: 'Calibration' })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Session setup' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Create session' })).not.toBeInTheDocument();
  });

  it('renders one row per imported pair with its assignment and scores', async () => {
    testMswServer.use(
      ...baseHandlers(
        sessionDetailPayload({
          pairs: [
            pairPayload(),
            pairPayload({
              id: PAIR_ID.replace('2222', '3333'),
              assigned_to: 'other@example.test',
              prescreen_status: 'excluded',
              score_a: 40,
              score_b: 40,
              judge_refusal: 'the trainer model returned HTTP 429',
            }),
          ],
        })
      ),
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json(sessionListPayload({ pending: 0 }))
      )
    );
    renderScreen();

    const table = await screen.findByLabelText('Imported pairs');
    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(3); // header + two pairs
    expect(within(table).getByText('member@example.test')).toBeInTheDocument();
    expect(within(table).getByText('other@example.test')).toBeInTheDocument();
    expect(within(table).getByText('Excluded')).toBeInTheDocument();
    // A pair the judge could not score says why, on the row.
    expect(within(table).getByText(/HTTP 429/)).toBeInTheDocument();
    expect(within(table).getByText('85')).toBeInTheDocument();
  });
});
