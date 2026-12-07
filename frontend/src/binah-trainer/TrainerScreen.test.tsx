/**
 * The standalone trainer screen, rendered from its DEFAULT entrypoint with no
 * host provider, no router and no app shell.
 *
 * That is the point of these cases: the source's page was reachable only through
 * ``renderAppRoutes``, so it could not prove it worked outside the shell. Here the
 * entrypoint supplies its own query client, so a hook error would be a failure
 * rather than a silent dependency on ambient context.
 */

import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { testMswServer } from '@/tests/setup';
import TrainerScreenEntrypoint, {
  getTrainerQueryClient,
  wireChoiceForScreenSide,
} from './index';
import {
  auditTrailPayload,
  COMPARISON_ID,
  recenterRunsPayload,
  SESSION_ID,
  sessionDetailPayload,
  sessionListPayload,
  TRAINER_API_ROOT,
} from './testFixtures';

// The display zone the screen formats in. Not UTC, not the runner zone
// (America/New_York, pinned in src/tests/setup.ts), so a zone-baking bug shows.
const displayZone = vi.hoisted(() => ({ current: 'America/Los_Angeles' as string | undefined }));
vi.mock('./displayZone', async importOriginal => ({
  ...(await importOriginal<typeof import('./displayZone')>()),
  useDisplayTimeZone: () => displayZone.current,
}));

function handlers({
  sessions = sessionListPayload(),
  detail = sessionDetailPayload(),
}: { sessions?: ReturnType<typeof sessionListPayload>; detail?: ReturnType<typeof sessionDetailPayload> } = {}) {
  return [
    http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () => HttpResponse.json(recenterRunsPayload())),
    http.get(`${TRAINER_API_ROOT}/audit-trail/`, () => HttpResponse.json(auditTrailPayload())),
    http.get(`${TRAINER_API_ROOT}/sessions/`, () => HttpResponse.json(sessions)),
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
  // The entrypoint owns a module singleton cache; without this, case 2 reads
  // case 1's data and the empty/error arms could never be reached.
  getTrainerQueryClient().clear();
  testMswServer.use(...handlers());
});
afterEach(() => {
  clearCookies();
  vi.restoreAllMocks();
});

describe('TrainerScreen read-only panels', () => {
  it('renders the training runs and preference history without a host shell', async () => {
    renderScreen();

    expect(await screen.findByRole('heading', { name: 'AI Trainer' })).toBeInTheDocument();

    const runsPanel = await screen.findByRole('region', { name: 'Training runs' });
    expect(within(runsPanel).getAllByText('Outbound messaging profile').length).toBeGreaterThan(0);
    expect(within(runsPanel).getByText('Scheduled')).toBeInTheDocument();
    expect(within(runsPanel).getByText('Ready for review')).toBeInTheDocument();
    expect(within(runsPanel).getByText('Pending admin review')).toBeInTheDocument();
    expect(within(runsPanel).getByText('Manual')).toBeInTheDocument();
    expect(within(runsPanel).getByText('Applied')).toBeInTheDocument();

    const auditPanel = screen.getByRole('region', { name: 'Preference history' });
    expect(
      within(auditPanel).getByText(/Trainer preferences applied — winning variant/)
    ).toBeInTheDocument();
    expect(within(auditPanel).getByText('Company research')).toBeInTheDocument();
    expect(within(auditPanel).getByText('-30 pts')).toBeInTheDocument();
    expect(within(auditPanel).getByText('+18 pts')).toBeInTheDocument();
    expect(within(auditPanel).getByText('Runs every 14 days')).toBeInTheDocument();
    expect(
      within(auditPanel).getByRole('progressbar', { name: 'Company research weight 50%' })
    ).toBeInTheDocument();

    // No raw payload leakage: UUIDs and snake_case keys never render.
    expect(screen.queryByText(/7c1f5e0a/)).not.toBeInTheDocument();
    expect(screen.queryByText(/pending_admin_review/)).not.toBeInTheDocument();
    expect(screen.queryByText(/company_research/)).not.toBeInTheDocument();
  });

  it('formats the audit instant in the display zone with its label', async () => {
    // The fixture records 18:22Z on Jul 9: 11:22 AM in Los Angeles, 2:22 PM in the
    // runner zone (America/New_York). The label has to say which, and it must be
    // the viewer's zone, not the runner's.
    renderScreen();

    const auditPanel = await screen.findByRole('region', { name: 'Preference history' });
    // Both fixture events land in the same minute, so this asserts the FORMAT and
    // the zone label rather than a single unique node.
    expect(
      (await within(auditPanel).findAllByText('Recorded Jul 9, 2026, 11:22 AM PT')).length
    ).toBeGreaterThan(0);
  });

  it('says Time unavailable for an unparseable created or recorded time', async () => {
    testMswServer.use(
      http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () =>
        HttpResponse.json({
          runs: [
            {
              ...recenterRunsPayload().runs[0],
              created_at: 'not-a-date',
              applied_at: 'not-a-date',
            },
          ],
          count: 1,
        })
      ),
      http.get(`${TRAINER_API_ROOT}/audit-trail/`, () =>
        HttpResponse.json({
          events: [{ ...auditTrailPayload().events[1], recorded_at: 'not-a-date' }],
          count: 1,
        })
      )
    );
    renderScreen();

    // Regex matchers: the sentence is built from several interpolations inside one
    // node, so an exact string would only match if nothing followed it.
    expect(await screen.findByText(/Created Time unavailable/)).toBeInTheDocument();
    expect(await screen.findByText(/Recorded Time unavailable/)).toBeInTheDocument();
    expect(screen.queryByText(/not-a-date|Invalid Date/)).not.toBeInTheDocument();
  });

  it('shows explicit empty states when the backend returns no rows', async () => {
    testMswServer.use(
      http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () =>
        HttpResponse.json({ runs: [], count: 0 })
      ),
      http.get(`${TRAINER_API_ROOT}/audit-trail/`, () =>
        HttpResponse.json({ events: [], count: 0 })
      )
    );
    renderScreen();

    expect(await screen.findByText(/No training runs yet/)).toBeInTheDocument();
    expect(await screen.findByText(/No trainer activity recorded yet/)).toBeInTheDocument();
  });

  it('shows error states with a working retry', async () => {
    let runsFailures = 0;
    testMswServer.use(
      http.get(`${TRAINER_API_ROOT}/recenter-runs/`, () => {
        runsFailures += 1;
        if (runsFailures <= 2) {
          return HttpResponse.json({ error: 'boom' }, { status: 500 });
        }
        return HttpResponse.json({
          runs: [
            {
              ...recenterRunsPayload().runs[1],
              status: 'in_progress',
              applied_at: null,
            },
          ],
          count: 1,
        });
      }),
      http.get(`${TRAINER_API_ROOT}/audit-trail/`, () =>
        HttpResponse.json({ error: 'boom' }, { status: 500 })
      )
    );
    const user = userEvent.setup();
    renderScreen();

    expect(
      await screen.findByText('Training runs could not be loaded.', undefined, { timeout: 4000 })
    ).toBeInTheDocument();
    expect(
      await screen.findByText('Preference history could not be loaded.', undefined, {
        timeout: 4000,
      })
    ).toBeInTheDocument();

    const runsPanel = screen.getByRole('region', { name: 'Training runs' });
    await user.click(within(runsPanel).getByRole('button', { name: 'Try again' }));

    expect(await screen.findByText('In progress')).toBeInTheDocument();
  });

  it('shows a calibration empty state when nothing is assigned', async () => {
    testMswServer.use(
      http.get(`${TRAINER_API_ROOT}/sessions/`, () =>
        HttpResponse.json({ sessions: [], count: 0 })
      )
    );
    renderScreen();

    expect(await screen.findByText(/No calibration sessions assigned to you yet/)).toBeInTheDocument();
  });
});

describe('TrainerScreen pair comparison', () => {
  it('shows the next pair with both candidates and their variants', async () => {
    renderScreen();

    const pair = await screen.findByLabelText('Next pair');
    expect(within(pair).getByText('Your Q3 rollout')).toBeInTheDocument();
    expect(within(pair).getByText('Quick question')).toBeInTheDocument();
    expect(within(pair).getByText('Company story heavy')).toBeInTheDocument();
    expect(within(pair).getByText('Prospect signal heavy')).toBeInTheDocument();
    expect(within(pair).getByText('Prescreen passed')).toBeInTheDocument();
  });

  it('posts the screen side the operator clicked', async () => {
    const posted: unknown[] = [];
    testMswServer.use(
      http.post(
        `${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/${COMPARISON_ID}/pick/`,
        async ({ request }) => {
          posted.push(await request.json());
          return HttpResponse.json({
            comparison: { ...sessionDetailPayload().next_comparison, choice: 'a' },
            comparisons_pending: 1,
            session_status: 'in_progress',
            ingestion: { ingested: false, reason: 'no_winning_choice' },
            apply: null,
          });
        }
      )
    );
    const user = userEvent.setup();
    renderScreen();

    const pair = await screen.findByLabelText('Next pair');
    await user.type(within(pair).getByLabelText(/Optional: describe what you would change/), 'shorter');
    await user.click(within(pair).getByRole('button', { name: 'Choose A' }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({ choice: 'a', edit_text: 'shorter' });
    // The ingestion refusal is reported, not smoothed into "saved".
    expect(
      await screen.findByText(/Learning skipped: no_winning_choice/)
    ).toBeInTheDocument();
  });

  it('maps a swapped pair so a click on the left card records the candidate actually seen', async () => {
    const posted: unknown[] = [];
    testMswServer.use(
      ...handlers({ detail: sessionDetailPayload({ swapped: true }) }),
      http.post(
        `${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/${COMPARISON_ID}/pick/`,
        async ({ request }) => {
          posted.push(await request.json());
          return HttpResponse.json({
            comparison: { ...sessionDetailPayload().next_comparison, choice: 'b' },
            comparisons_pending: 1,
            session_status: 'in_progress',
            ingestion: { ingested: false, reason: 'no_winning_choice' },
            apply: null,
          });
        }
      )
    );
    const user = userEvent.setup();
    renderScreen();

    const pair = await screen.findByLabelText('Next pair');
    // Left card is wire candidate_b on a swapped pair.
    expect(within(pair).getByText('Quick question')).toBeInTheDocument();
    expect(
      within(pair).getByText(/Shown reversed: the left card is the second candidate on file/)
    ).toBeInTheDocument();

    await user.click(within(pair).getByRole('button', { name: 'Choose A' }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({ choice: 'b', edit_text: '' });
  });

  it('offers neither and records it as neither', async () => {
    const posted: unknown[] = [];
    testMswServer.use(
      http.post(
        `${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/${COMPARISON_ID}/pick/`,
        async ({ request }) => {
          posted.push(await request.json());
          return HttpResponse.json({
            comparison: { ...sessionDetailPayload().next_comparison, choice: 'neither' },
            comparisons_pending: 1,
            session_status: 'in_progress',
            ingestion: { ingested: false, reason: 'no_winning_choice' },
            apply: null,
          });
        }
      )
    );
    const user = userEvent.setup();
    renderScreen();

    const pair = await screen.findByLabelText('Next pair');
    await user.click(within(pair).getByRole('button', { name: 'Neither' }));

    await waitFor(() => expect(posted).toHaveLength(1));
    expect(posted[0]).toEqual({ choice: 'neither', edit_text: '' });
  });

  it('sends the CSRF token the server handed out with the session cookie', async () => {
    let csrfHeader: string | null = null;
    testMswServer.use(
      http.post(
        `${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/${COMPARISON_ID}/pick/`,
        ({ request }) => {
          csrfHeader = request.headers.get('X-CSRFToken');
          return HttpResponse.json({
            comparison: { ...sessionDetailPayload().next_comparison, choice: 'a' },
            comparisons_pending: 1,
            session_status: 'in_progress',
            ingestion: { ingested: false, reason: 'no_winning_choice' },
            apply: null,
          });
        }
      )
    );
    // Django issues the non-httpOnly csrftoken cookie at login; the shared client
    // echoes it on every unsafe method. Without this, a session-cookie write is a
    // 403 in production.
    document.cookie = 'csrftoken=test-csrf-token; path=/';
    const user = userEvent.setup();
    renderScreen();

    const pair = await screen.findByLabelText('Next pair');
    await user.click(within(pair).getByRole('button', { name: 'Choose B' }));

    await waitFor(() => expect(csrfHeader).toBe('test-csrf-token'));
  });

  it('shows the backend refusal reason when the decision closes the session but cannot apply', async () => {
    testMswServer.use(
      http.post(
        `${TRAINER_API_ROOT}/sessions/${SESSION_ID}/comparisons/${COMPARISON_ID}/pick/`,
        () =>
          HttpResponse.json({
            comparison: { ...sessionDetailPayload().next_comparison, choice: 'a' },
            comparisons_pending: 0,
            session_status: 'in_progress',
            ingestion: { ingested: false, reason: 'no_winning_choice' },
            apply: { applied: false, reason: 'no_variant_keys_in_choices' },
          })
      )
    );
    const user = userEvent.setup();
    renderScreen();

    const pair = await screen.findByLabelText('Next pair');
    await user.click(within(pair).getByRole('button', { name: 'Choose A' }));

    expect(
      await screen.findByText(/Not applied yet: no_variant_keys_in_choices/)
    ).toBeInTheDocument();
  });
});

describe('TrainerScreen session actions', () => {
  it('applies, and reports the refusal reason verbatim when the session cannot be applied', async () => {
    testMswServer.use(
      http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/apply/`, () =>
        HttpResponse.json(
          { applied: false, reason: 'comparisons_pending' },
          { status: 409 }
        )
      )
    );
    const user = userEvent.setup();
    renderScreen();

    await user.click(await screen.findByRole('button', { name: 'Apply learned weights' }));

    expect(await screen.findByText('The session cannot be applied yet.')).toBeInTheDocument();
    expect(screen.getByText(/Reason: comparisons_pending/)).toBeInTheDocument();
  });

  it('re-centers and reports the new session', async () => {
    testMuxServerRecenter();
    const user = userEvent.setup();
    renderScreen();

    await user.click(await screen.findByRole('button', { name: 'Start re-centering' }));

    expect(await screen.findByText('Re-centering session created.')).toBeInTheDocument();
  });

  it('records an admin acceptance of the applied weights', async () => {
    let decision: unknown = null;
    testMswServer.use(
      http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/review/`, async ({ request }) => {
        decision = await request.json();
        return HttpResponse.json({
          recorded: true,
          decision: 'accepted',
          review_status: 'accepted_by_admin',
          applied_weights_review: null,
        });
      })
    );
    const user = userEvent.setup();
    renderScreen();

    await user.click(await screen.findByRole('button', { name: 'Accept applied weights' }));

    await waitFor(() => expect(decision).toEqual({ decision: 'accepted', note: '' }));
    expect(await screen.findByText('Review recorded.')).toBeInTheDocument();
  });

  it('shows the applied weights with their review status once the session is applied', async () => {
    testMswServer.use(...handlers({ detail: sessionDetailPayload({ applied: true }) }));
    renderScreen();

    const block = await screen.findByLabelText('Applied weights');
    expect(within(block).getByText('Pending admin review')).toBeInTheDocument();
    expect(
      within(block).getByRole('progressbar', { name: 'Company research weight 80%' })
    ).toBeInTheDocument();
    expect(within(block).getByText(/Wins: Company story heavy 3/)).toBeInTheDocument();
  });
});

function testMuxServerRecenter() {
  testMswServer.use(
    http.post(`${TRAINER_API_ROOT}/sessions/${SESSION_ID}/recenter/`, () =>
      HttpResponse.json(
        {
          created: true,
          session_id: 'cccccccc-3333-4333-8333-333333333333',
          recenter_session_id: 'cccccccc-3333-4333-8333-333333333333',
          source_session_id: SESSION_ID,
          purpose: 'recentering',
          applied_weights_review: null,
        },
        { status: 201 }
      )
    )
  );
}

describe('wireChoiceForScreenSide', () => {
  it('keeps the side when the pair was not swapped', () => {
    expect(wireChoiceForScreenSide('a', false)).toBe('a');
    expect(wireChoiceForScreenSide('b', false)).toBe('b');
  });

  it('flips the side when the pair was swapped', () => {
    expect(wireChoiceForScreenSide('a', true)).toBe('b');
    expect(wireChoiceForScreenSide('b', true)).toBe('a');
  });
});
