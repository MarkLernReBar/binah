import { http, HttpResponse } from 'msw';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiClientError } from './apiClient';
import {
  ANONYMOUS_SESSION,
  ensureCsrfToken,
  fetchSession,
  login,
  logout,
  SESSION_LOGIN_PATH,
  SESSION_LOGOUT_PATH,
  SESSION_REQUEST_PATH,
} from './session';
import { testMswServer, TEST_SESSION } from '@/tests/setup';

function clearCookies() {
  for (const part of document.cookie.split(';')) {
    const name = part.split('=')[0]?.trim();
    if (name) document.cookie = `${name}=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/`;
  }
}

beforeEach(() => clearCookies());
afterEach(() => {
  clearCookies();
  vi.restoreAllMocks();
});

describe('fetchSession', () => {
  it('reads the authenticated session the server reports', async () => {
    await expect(fetchSession()).resolves.toEqual(TEST_SESSION);
  });

  it('reads an unauthenticated session as a session, not an error', async () => {
    testMswServer.use(
      http.get(`*/api${SESSION_REQUEST_PATH}`, () =>
        HttpResponse.json({ authenticated: false })
      )
    );
    await expect(fetchSession()).resolves.toEqual(ANONYMOUS_SESSION);
  });

  it('refuses an unreadable body instead of inventing a session', async () => {
    testMswServer.use(
      http.get(`*/api${SESSION_REQUEST_PATH}`, () =>
        HttpResponse.json({ authenticated: true, username: 'someone' })
      )
    );
    await expect(fetchSession()).rejects.toBeInstanceOf(ApiClientError);
  });
});

describe('login', () => {
  it('posts the credentials to the session login path and returns the session', async () => {
    const seen: Array<{ body: unknown; csrf: string | null }> = [];
    testMswServer.use(
      http.post(`*/api${SESSION_LOGIN_PATH}`, async ({ request }) => {
        seen.push({
          body: await request.json(),
          csrf: request.headers.get('x-csrftoken'),
        });
        return HttpResponse.json(TEST_SESSION);
      })
    );
    document.cookie = 'csrftoken=token-from-cookie; path=/';

    await expect(login('operator', 'secret')).resolves.toEqual(TEST_SESSION);
    expect(seen).toEqual([{ body: { username: 'operator', password: 'secret' }, csrf: 'token-from-cookie' }]);
  });

  it('retries once when the stale CSRF token was rotated, and sends the new one', async () => {
    const tokens: Array<string | null> = [];
    document.cookie = 'csrftoken=stale-token; path=/';
    testMswServer.use(
      http.post(`*/api${SESSION_LOGIN_PATH}`, ({ request }) => {
        const token = request.headers.get('x-csrftoken');
        tokens.push(token);
        if (token === 'stale-token') {
          // Django rotates the cookie when the presented token no longer matches.
          return new HttpResponse(
            JSON.stringify({ detail: 'CSRF Failed: CSRF token incorrect.' }),
            {
              status: 403,
              headers: {
                'Content-Type': 'application/json',
                'Set-Cookie': 'csrftoken=fresh-token; Path=/',
              },
            }
          );
        }
        return HttpResponse.json(TEST_SESSION);
      })
    );

    await expect(login('operator', 'secret')).resolves.toEqual(TEST_SESSION);
    expect(tokens).toEqual(['stale-token', 'fresh-token']);
  });

  it('does not retry an origin-check CSRF refusal, which a second request cannot fix', async () => {
    let attempts = 0;
    document.cookie = 'csrftoken=present; path=/';
    testMswServer.use(
      http.post(`*/api${SESSION_LOGIN_PATH}`, () => {
        attempts += 1;
        return HttpResponse.json(
          { detail: 'CSRF Failed: Origin checking failed - https://evil.example does not match any trusted origins.' },
          { status: 403 }
        );
      })
    );

    await expect(login('operator', 'secret')).rejects.toBeInstanceOf(ApiClientError);
    expect(attempts).toBe(1);
  });

  it('surfaces a wrong credential as an error, never as a session', async () => {
    testMswServer.use(
      http.post(`*/api${SESSION_LOGIN_PATH}`, () =>
        HttpResponse.json({ detail: 'Unable to log in with provided credentials.' }, { status: 401 })
      )
    );
    const error = await login('operator', 'wrong').catch(caught => caught);
    expect(error).toBeInstanceOf(ApiClientError);
    expect((error as ApiClientError).status).toBe(401);
  });
});

describe('logout', () => {
  it('posts to the logout path', async () => {
    let calls = 0;
    testMswServer.use(
      http.post(`*/api${SESSION_LOGOUT_PATH}`, () => {
        calls += 1;
        return new HttpResponse(null, { status: 204 });
      })
    );
    await logout();
    expect(calls).toBe(1);
  });

  it('reports a refused logout to the shell', async () => {
    testMswServer.use(
      http.post(`*/api${SESSION_LOGOUT_PATH}`, () => new HttpResponse(null, { status: 500 }))
    );
    await expect(logout()).rejects.toBeInstanceOf(ApiClientError);
  });
});

describe('ensureCsrfToken', () => {
  it('prefers the token already in the cookie', async () => {
    document.cookie = 'csrftoken=present; path=/';
    await expect(ensureCsrfToken()).resolves.toBe('present');
  });

  it('reads a token out of the session answer when the cookie was absent', async () => {
    testMswServer.use(
      http.get(`*/api${SESSION_REQUEST_PATH}`, () => {
        document.cookie = 'csrftoken=from-session-read; path=/';
        return HttpResponse.json({ authenticated: false });
      })
    );
    await expect(ensureCsrfToken()).resolves.toBe('from-session-read');
  });

  it('answers null when nothing hands out a token', async () => {
    testMswServer.use(
      http.get(`*/api${SESSION_REQUEST_PATH}`, () => HttpResponse.json({ authenticated: false }))
    );
    await expect(ensureCsrfToken()).resolves.toBeNull();
  });
});
