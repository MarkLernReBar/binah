/**
 * The connected-sources journey, against the HTTP contract rather than mocks of
 * this module's own functions:
 *
 * - an administrator connects a source with an explicit sharing acknowledgment,
 *   the token is written once and cleared, the list shows the saved row, and a
 *   sync reports what the server actually said;
 * - a failed sync and a pause report their real state, never a success;
 * - a member sees no admin control and this page reads nothing;
 * - a queued sync is presented as started, not finished.
 *
 * CSRF is asserted on the create request: the cookie `csrftoken` is read by the
 * shared API client and echoed as `X-CSRFToken`, so this proves the wiring rather
 * than restating it.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { testMswServer, TEST_SESSION } from '@/tests/setup';

import { SourcesPage } from './SourcesPage';
import type { SourceConnection } from './sourceContracts';
import { DREAMING_REPORT_PATH, REVIEW_QUEUE_PATH } from './sourcesRoutes';

const SOURCES_URL = '*/api/v1/sources/';
const SOURCE_URL = '*/api/v1/sources/:id/';
const SYNC_URL = '*/api/v1/sources/:id/sync/';
const DREAMING_URL = '*/api/v1/organization-knowledge/brain/dreaming/settings/';

const EXISTING_ID = '11111111-1111-4111-8111-111111111111';
const NEW_ID = '22222222-2222-4222-8222-222222222222';

const CONSENT =
  'Model assistance is off unless you turn it on. When it is on, the text of items from this ' +
  "source is sent to your workspace's configured decision and extraction providers, which can " +
  'incur charges. Only public material you have already chosen to share with workspace review is ' +
  'sent, and everything stays a proposal for a person to approve.';

function connection(overrides: Partial<SourceConnection> = {}): SourceConnection {
  return {
    id: EXISTING_ID,
    provider: 'slack',
    locator: 'C0123456789',
    label: 'Support conversations',
    enabled: true,
    share_with_workspace: true,
    model_assisted: false,
    model_state: '',
    model_reason: '',
    last_status: 'never',
    last_count: 0,
    last_synced_at: null,
    last_error: '',
    ...overrides,
  };
}

/** Every list answer carries the server's consent sentence. */
function listBody(connections: SourceConnection[]) {
  return { connections, model_assist_consent: CONSENT };
}

function renderSources() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/sources']}>
        <SourcesPage />
      </MemoryRouter>
    </QueryClientProvider>
  );
}

beforeEach(() => {
  document.cookie = 'csrftoken=test-csrf-token; path=/';
});

afterEach(() => {
  document.cookie = 'csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/';
});

describe('connected sources admin page', () => {
  it('saves a connection with consent, clears the token, syncs it and reports new proposals', async () => {
    const user = userEvent.setup();
    const connections: SourceConnection[] = [
      connection({
        id: '33333333-3333-4333-8333-333333333333',
        provider: 'github',
        locator: 'binah-org/binah',
        label: 'Public repository',
        last_status: 'succeeded',
        last_count: 2,
        last_synced_at: '2026-12-04T09:00:00Z',
      }),
    ];
    let created: Record<string, unknown> | null = null;
    let csrfHeader: string | null = null;

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: true, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody(connections))),
      http.post(SOURCES_URL, async ({ request }) => {
        csrfHeader = request.headers.get('X-CSRFToken');
        created = (await request.json()) as Record<string, unknown>;
        const saved = connection({
          id: NEW_ID,
          provider: 'hubspot',
          locator: '987654',
          label: 'Deals pipeline',
          last_status: 'never',
          last_count: 0,
        });
        connections.push(saved);
        return HttpResponse.json(saved, { status: 201 });
      }),
      http.post(SYNC_URL, ({ params }) => {
        const index = connections.findIndex(row => row.id === params.id);
        const updated: SourceConnection = {
          ...connections[index]!,
          last_status: 'succeeded',
          last_count: 3,
          last_synced_at: '2026-12-05T14:00:00Z',
        };
        connections[index] = updated;
        return HttpResponse.json(updated);
      })
    );

    renderSources();

    expect(await screen.findByText('Public repository')).toBeInTheDocument();
    expect(await screen.findByTestId('sources-nightly-state')).toHaveTextContent('02:00 UTC');
    expect(screen.getByRole('link', { name: 'Open the dreaming report' })).toHaveAttribute(
      'href',
      DREAMING_REPORT_PATH
    );

    await user.selectOptions(screen.getByLabelText('Provider'), 'hubspot');
    expect(screen.getByLabelText(/Pipeline ID/)).toBeInTheDocument();
    expect(
      screen.getByRole('list', { name: 'What Binah can read from HubSpot' })
    ).toHaveTextContent(
      'Read deal records in the selected pipeline: name, stage, amount and close date'
    );

    await user.type(screen.getByLabelText(/Connection label/), 'Deals pipeline');
    await user.type(screen.getByLabelText(/Pipeline ID/), '987654');
    await user.type(screen.getByLabelText(/Access token/), 'pat-secret');

    // Nothing is sent until the operator records the sharing acknowledgment.
    expect(screen.getByTestId('sources-create-submit')).toBeDisabled();
    await user.click(
      screen.getByRole('checkbox', { name: /shared with everyone in this workspace/i })
    );
    expect(screen.getByTestId('sources-create-submit')).toBeEnabled();
    await user.click(screen.getByTestId('sources-create-submit'));

    expect(await screen.findByText('Connection saved')).toBeInTheDocument();
    expect(
      screen.getByText(/Binah has not read it yet: run the first sync from the list below\./)
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(created).toEqual({
        provider: 'hubspot',
        locator: '987654',
        label: 'Deals pipeline',
        token: 'pat-secret',
        share_with_workspace: true,
        // Sent as a real boolean: off by default, never inferred from absence.
        model_assisted: false,
      })
    );
    expect(csrfHeader).toBe('test-csrf-token');
    // The write-only token is not kept in the form after a successful save.
    expect((screen.getByLabelText(/Access token/) as HTMLInputElement).value).toBe('');

    const row = await screen.findByTestId(`source-row-${NEW_ID}`);
    expect(within(row).getByText('Not synced yet')).toBeInTheDocument();

    await user.click(within(row).getByTestId(`source-sync-${NEW_ID}`));

    expect(
      await within(row).findByText('Sync finished. 3 new proposals are waiting for review.')
    ).toBeInTheDocument();
    expect(within(row).getByText('Synced')).toBeInTheDocument();
    expect(
      within(row).getByText(/3 new proposals are waiting for review from the last sync\./)
    ).toBeInTheDocument();
    expect(within(row).getAllByRole('link', { name: 'Review proposals' })[0]).toHaveAttribute(
      'href',
      REVIEW_QUEUE_PATH
    );
  });

  it('reports a failed sync and a pause as what they are', async () => {
    const user = userEvent.setup();
    const connections: SourceConnection[] = [
      connection({
        last_status: 'failed',
        last_count: 0,
        last_synced_at: '2026-12-04T09:00:00Z',
        last_error: 'Slack returned 401: token revoked',
      }),
    ];
    let patched: Record<string, unknown> | null = null;

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: false, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody(connections))),
      http.post(SYNC_URL, () => {
        const updated: SourceConnection = {
          ...connections[0]!,
          last_status: 'failed',
          last_error: 'Slack rate limited this token',
          last_synced_at: '2026-12-05T10:00:00Z',
        };
        connections[0] = updated;
        return HttpResponse.json(updated);
      }),
      http.patch(SOURCE_URL, async ({ request, params }) => {
        patched = (await request.json()) as Record<string, unknown>;
        const index = connections.findIndex(row => row.id === params.id);
        const updated: SourceConnection = {
          ...connections[index]!,
          enabled: Boolean(patched.enabled),
        };
        connections[index] = updated;
        return HttpResponse.json(updated);
      })
    );

    renderSources();

    expect(await screen.findByText('Sync failed')).toBeInTheDocument();
    expect(screen.getByTestId('source-last-error')).toHaveTextContent(
      'Slack returned 401: token revoked'
    );

    await user.click(screen.getByTestId(`source-sync-${EXISTING_ID}`));
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The sync failed: Slack rate limited this token'
    );
    expect(screen.getByText('Sync failed')).toBeInTheDocument();

    await user.click(screen.getByTestId(`source-toggle-${EXISTING_ID}`));
    await waitFor(() => expect(patched).toEqual({ enabled: false }));
    expect(
      await screen.findByText('Paused. Binah will not read this source until you resume it.')
    ).toBeInTheDocument();
    expect(screen.getByTestId(`source-sync-${EXISTING_ID}`)).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Resume' })).toBeInTheDocument();
  });

  it('hides every admin control from a member and reads nothing', async () => {
    let listReads = 0;
    let dreamingReads = 0;

    testMswServer.use(
      http.get('*/api/session/', () => HttpResponse.json({ ...TEST_SESSION, role: 'user' })),
      http.get(SOURCES_URL, () => {
        listReads += 1;
        return HttpResponse.json({ connections: [] });
      }),
      http.get(DREAMING_URL, () => {
        dreamingReads += 1;
        return HttpResponse.json({ enabled: true, utc_hour: 2 });
      })
    );

    renderSources();

    expect(await screen.findByTestId('sources-admin-only')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Save connection' })).toBeNull();
    expect(screen.queryByLabelText('Access token')).toBeNull();
    expect(screen.queryByLabelText('Provider')).toBeNull();
    expect(listReads).toBe(0);
    expect(dreamingReads).toBe(0);
  });

  it('presents a queued sync as started, never as finished', async () => {
    const user = userEvent.setup();
    const connections: SourceConnection[] = [connection()];

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: true, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody(connections))),
      http.post(SYNC_URL, () => {
        const updated: SourceConnection = { ...connections[0]!, last_status: 'pending' };
        connections[0] = updated;
        return HttpResponse.json(updated);
      })
    );

    renderSources();

    expect(await screen.findByText('Not synced yet')).toBeInTheDocument();
    await user.click(screen.getByTestId(`source-sync-${EXISTING_ID}`));

    expect(
      await screen.findByText(
        'Sync queued. Binah has not read this source yet; new proposals appear when it finishes.'
      )
    ).toBeInTheDocument();
    expect(screen.queryByText(/Sync finished/)).toBeNull();
    expect(screen.getByText('Queued')).toBeInTheDocument();
  });

  it('turns the 02:00 UTC nightly run off through the settings route', async () => {
    const user = userEvent.setup();
    let patched: Record<string, unknown> | null = null;

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: true, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody([]))),
      http.patch(DREAMING_URL, async ({ request }) => {
        patched = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ enabled: false, utc_hour: 2 });
      })
    );

    renderSources();

    const toggle = await screen.findByRole('switch', { name: 'Nightly run at 02:00 UTC' });
    expect(toggle).toHaveAttribute('aria-checked', 'true');
    await user.click(toggle);

    await waitFor(() => expect(patched).toEqual({ enabled: false }));
    expect(await screen.findByTestId('sources-nightly-state')).toHaveTextContent(
      'Off. Nothing runs overnight until you turn it on.'
    );
    expect(screen.getByRole('switch', { name: 'Nightly run at 02:00 UTC' })).toHaveAttribute(
      'aria-checked',
      'false'
    );
  });

  it('keeps a partial sync open with a continue action', async () => {
    const user = userEvent.setup();
    const connections: SourceConnection[] = [
      connection({ last_status: 'partial', last_count: 1, last_synced_at: '2026-12-05T08:00:00Z' }),
    ];

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: true, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody(connections))),
      http.post(SYNC_URL, () => {
        const updated: SourceConnection = {
          ...connections[0]!,
          last_status: 'partial',
          last_count: 4,
          last_synced_at: '2026-12-05T11:00:00Z',
        };
        connections[0] = updated;
        return HttpResponse.json(updated);
      })
    );

    renderSources();

    const row = await screen.findByTestId(`source-row-${EXISTING_ID}`);
    expect(within(row).getByRole('button', { name: 'Continue sync' })).toBeInTheDocument();

    await user.click(within(row).getByTestId(`source-sync-${EXISTING_ID}`));

    expect(
      await within(row).findByText(
        'Sync finished partway. 4 new proposals are waiting for review so far. Continue the sync to read the rest.'
      )
    ).toBeInTheDocument();
  });

  it('shows the server’s model-assistance consent and records the opt-in', async () => {
    const user = userEvent.setup();
    const connections: SourceConnection[] = [];
    let created: Record<string, unknown> | null = null;

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: false, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody(connections))),
      http.post(SOURCES_URL, async ({ request }) => {
        created = (await request.json()) as Record<string, unknown>;
        const saved = connection({
          id: NEW_ID,
          provider: 'github',
          locator: 'binah-org/binah',
          label: 'Public repository',
          model_assisted: true,
        });
        connections.push(saved);
        return HttpResponse.json(saved, { status: 201 });
      })
    );

    renderSources();

    // The consent sentence is the backend's own words, not a local paraphrase.
    expect(await screen.findByText(CONSENT)).toBeInTheDocument();
    const modelCheckbox = screen.getByRole('checkbox', {
      name: /Classify this source's items with our model/,
    });
    expect(modelCheckbox).not.toBeChecked();

    await user.selectOptions(screen.getByLabelText('Provider'), 'github');
    await user.type(screen.getByLabelText(/Connection label/), 'Public repository');
    await user.type(screen.getByLabelText(/Public repository/), 'binah-org/binah');
    await user.click(
      screen.getByRole('checkbox', { name: /shared with everyone in this workspace/i })
    );
    await user.click(modelCheckbox);
    await user.click(screen.getByTestId('sources-create-submit'));

    await waitFor(() => expect(created).not.toBeNull());
    expect((created as unknown as Record<string, unknown>).model_assisted).toBe(true);
  });

  it('turns model assistance on for an existing source and reports what the last run used', async () => {
    const user = userEvent.setup();
    const connections: SourceConnection[] = [
      connection({
        id: EXISTING_ID,
        model_assisted: true,
        model_state: 'unavailable',
        model_reason: 'Aria\'s model is not switched on for this workspace.',
        last_status: 'succeeded',
        last_count: 1,
        last_synced_at: '2026-12-05T09:00:00Z',
      }),
    ];
    let patched: Record<string, unknown> | null = null;

    testMswServer.use(
      http.get(DREAMING_URL, () => HttpResponse.json({ enabled: false, utc_hour: 2 })),
      http.get(SOURCES_URL, () => HttpResponse.json(listBody(connections))),
      http.patch(SOURCE_URL, async ({ request }) => {
        patched = (await request.json()) as Record<string, unknown>;
        const updated: SourceConnection = { ...connections[0]!, model_assisted: false };
        connections[0] = updated;
        return HttpResponse.json(updated);
      })
    );

    renderSources();

    const row = await screen.findByTestId(`source-row-${EXISTING_ID}`);
    // "Rule-based" and "your model was unavailable" are different facts.
    expect(within(row).getByTestId(`source-model-state-${EXISTING_ID}`)).toHaveTextContent(
      'your model was unavailable, so items were classified by rules'
    );

    await user.click(within(row).getByTestId(`source-model-${EXISTING_ID}`));

    await waitFor(() => expect(patched).toEqual({ model_assisted: false }));
    expect(
      await within(row).findByText(
        'Model assistance is off. Items are classified by rules only.'
      )
    ).toBeInTheDocument();
    expect(within(row).getByTestId(`source-model-state-${EXISTING_ID}`)).toHaveTextContent(
      'classified by rules only'
    );
  });
});
