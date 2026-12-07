import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';
import { testMswServer, TEST_SESSION } from '@/tests/setup';
import { App } from './App';

function renderApp(entry = '/knowledge') {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false },
      mutations: { retry: false },
    },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>
  );
  return { ...view, client };
}

describe('App session gate', () => {
  it('shows the sign-in page for an unauthenticated session and never the signed-in frame', async () => {
    testMswServer.use(
      http.get('*/api/session/', () => HttpResponse.json({ authenticated: false }))
    );
    renderApp();
    expect(await screen.findByTestId('login-page')).toBeInTheDocument();
    expect(screen.queryByTestId('session-signout')).toBeNull();
  });

  it('reads the tenant, role and username back from the session', async () => {
    renderApp();
    expect(await screen.findByTestId('session-organization')).toHaveTextContent(
      TEST_SESSION.organization.name
    );
    expect(screen.getByTestId('session-role')).toHaveTextContent('admin · can review');
    expect(screen.getByTestId('session-username')).toHaveTextContent(TEST_SESSION.username);
  });

  it('reports a failed session read with a retry instead of a fabricated account', async () => {
    testMswServer.use(
      http.get('*/api/session/', () => HttpResponse.json({ detail: 'boom' }, { status: 503 }))
    );
    renderApp();
    expect(await screen.findByTestId('session-error')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.queryByTestId('session-organization')).toBeNull();
  });

  it('signs in through the session login endpoint and lands on the product', async () => {
    let signedIn = false;
    testMswServer.use(
      http.get('*/api/session/', () =>
        HttpResponse.json(signedIn ? TEST_SESSION : { authenticated: false })
      ),
      http.post('*/api/session/login/', async ({ request }) => {
        const body = (await request.json()) as { username: string; password: string };
        if (body.username !== TEST_SESSION.username || body.password !== 'secret') {
          return HttpResponse.json({ detail: 'No active account found.' }, { status: 401 });
        }
        signedIn = true;
        return HttpResponse.json(TEST_SESSION);
      })
    );
    renderApp();
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText('Username'), TEST_SESSION.username);
    await user.type(screen.getByLabelText('Password'), 'secret');
    await user.click(screen.getByTestId('login-submit'));
    expect(await screen.findByTestId('session-organization')).toHaveTextContent(
      TEST_SESSION.organization.name
    );
    expect(screen.queryByTestId('login-page')).toBeNull();
  });

  it('keeps the form on a refused sign-in and says what happened', async () => {
    testMswServer.use(
      http.get('*/api/session/', () => HttpResponse.json({ authenticated: false })),
      http.post('*/api/session/login/', () =>
        HttpResponse.json({ detail: 'No active account found.' }, { status: 401 })
      )
    );
    renderApp();
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText('Username'), 'someone');
    await user.type(screen.getByLabelText('Password'), 'wrong');
    await user.click(screen.getByTestId('login-submit'));
    expect(await screen.findByTestId('login-error')).toHaveTextContent(
      'That username and password were not accepted.'
    );
    expect(screen.getByTestId('login-page')).toBeInTheDocument();
  });

  it('signs out through the session logout endpoint and returns to the sign-in page', async () => {
    let signedIn = true;
    testMswServer.use(
      http.get('*/api/session/', () =>
        HttpResponse.json(signedIn ? TEST_SESSION : { authenticated: false })
      ),
      http.post('*/api/session/logout/', () => {
        signedIn = false;
        return new HttpResponse(null, { status: 204 });
      })
    );
    renderApp();
    const user = userEvent.setup();
    await screen.findByTestId('session-organization');
    await user.click(screen.getByTestId('session-signout'));
    await waitFor(() => expect(screen.getByTestId('login-page')).toBeInTheDocument());
    expect(screen.queryByTestId('session-organization')).toBeNull();
  });

  it('drops the previous tenant\'s cached reads when the session ends', async () => {
    let signedIn = true;
    testMswServer.use(
      http.get('*/api/session/', () =>
        HttpResponse.json(signedIn ? TEST_SESSION : { authenticated: false })
      ),
      http.post('*/api/session/logout/', () => {
        signedIn = false;
        return new HttpResponse(null, { status: 204 });
      })
    );
    const { client } = renderApp();
    const user = userEvent.setup();
    await screen.findByTestId('session-organization');
    // A read the previous session left in the cache, as a Knowledge page would.
    client.setQueryData(['knowledge-workspace', TEST_SESSION.organization.id], { claims: [] });
    await user.click(screen.getByTestId('session-signout'));
    await waitFor(() => expect(screen.getByTestId('login-page')).toBeInTheDocument());
    const keys = client
      .getQueryCache()
      .getAll()
      .map(query => JSON.stringify(query.queryKey));
    expect(keys).not.toContain(JSON.stringify(['knowledge-workspace', TEST_SESSION.organization.id]));
    expect(keys).toContain(JSON.stringify(['session']));
  });

  it('mounts the Company Brain at /knowledge and redirects anything else there', async () => {
    renderApp('/somewhere-else');
    expect(await screen.findByTestId('knowledge-workspace')).toBeInTheDocument();
  });

  it('mounts the Sources admin page at /sources and offers it in the navigation', async () => {
    testMswServer.use(
      http.get('*/api/v1/sources/', () => HttpResponse.json({ connections: [] })),
      http.get('*/api/v1/organization-knowledge/brain/dreaming/settings/', () =>
        HttpResponse.json({ enabled: true, utc_hour: 2 })
      )
    );
    renderApp('/sources');
    expect(await screen.findByRole('heading', { level: 1, name: 'Sources' })).toBeInTheDocument();
    expect(await screen.findByText('No source is connected')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Sources' })).toHaveAttribute('href', '/sources');
  });

  it('does not offer Sources to a member who cannot administer them', async () => {
    testMswServer.use(
      http.get('*/api/session/', () => HttpResponse.json({ ...TEST_SESSION, role: 'user' }))
    );
    renderApp();
    await screen.findByTestId('session-role');
    expect(screen.queryByRole('link', { name: 'Sources' })).toBeNull();
  });
});
