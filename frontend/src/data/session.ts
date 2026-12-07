/**
 * Binah session contract.
 *
 * The one identity source this product has. The backend answers it at
 * `/api/session/` (cookie session, same origin), and every other read in the
 * product is a Knowledge read behind the same Django session:
 *
 *   GET  /api/session/        -> { authenticated: true, user_id, username, role,
 *                                 organization: { id, name } }
 *                             -> { authenticated: false }
 *   POST /api/session/login/    { username, password }
 *   POST /api/session/logout/   {}
 *
 * The payload is parsed, never trusted by shape: a malformed body is an error
 * the operator is told about, not an authenticated session.
 */
import { z } from 'zod';
import { ApiClientError, isAbortError, readCsrfToken, requestJson } from './apiClient';
import { csrfFailureClass } from './httpErrors';

/** The prefix the session endpoints live under (not the `/api/v1` data prefix). */
export const SESSION_BASE_URL = '/api';
export const SESSION_REQUEST_PATH = '/session/';
export const SESSION_LOGIN_PATH = '/session/login/';
export const SESSION_LOGOUT_PATH = '/session/logout/';

const organizationSchema = z.object({
  id: z.union([z.string(), z.number()]).transform(value => String(value)),
  name: z.string(),
});

const authenticatedSchema = z.object({
  authenticated: z.literal(true),
  user_id: z.string().min(1),
  username: z.string().min(1),
  role: z.string(),
  organization: organizationSchema,
});

const anonymousSchema = z.object({
  authenticated: z.literal(false),
});

const sessionPayloadSchema = z.discriminatedUnion('authenticated', [
  authenticatedSchema,
  anonymousSchema,
]);

export type SessionOrganization = { id: string; name: string };

export type SessionView =
  | {
      authenticated: true;
      user_id: string;
      username: string;
      role: string;
      organization: SessionOrganization;
    }
  | { authenticated: false };

export const ANONYMOUS_SESSION: SessionView = { authenticated: false };

function parseSession(raw: unknown): SessionView {
  const parsed = sessionPayloadSchema.safeParse(raw);
  if (!parsed.success) {
    throw new ApiClientError(
      'The server answered the session check with an unreadable body.',
      200,
      raw
    );
  }
  return parsed.data;
}

export async function fetchSession(options: { signal?: AbortSignal } = {}): Promise<SessionView> {
  const raw = await requestJson<unknown>(SESSION_REQUEST_PATH, {
    baseUrl: SESSION_BASE_URL,
    ...(options.signal ? { signal: options.signal } : {}),
  });
  return parseSession(raw);
}

/** The session endpoint issues the same-origin CSRF cookie on the first read. */
export async function ensureCsrfToken(): Promise<string | null> {
  const token = readCsrfToken();
  if (token) return token;
  await fetchSession();
  return readCsrfToken();
}

/**
 * A 403 the server attributed to a STALE CSRF token.
 *
 * `csrfFailureClass` reads the raw body, which is the only place Django says
 * `CSRF Failed: CSRF token missing/incorrect.` — the operator-facing copy has
 * already replaced it with a plain sentence. The `origin` class is deliberately
 * not retried: a trusted-origins gap is a deployment fact, and a second identical
 * request cannot change it.
 */
function isStaleCsrfTokenRefusal(error: unknown): boolean {
  if (!(error instanceof ApiClientError) || error.status !== 403) return false;
  return csrfFailureClass(error.payload) === 'token';
}

/**
 * Signs in and returns the authenticated session the server reports.
 *
 * One retry, and only for a CSRF refusal: Django hands out the token on the
 * refusal response, so the retry carries a token the first attempt could not
 * have had. Any other failure is rethrown untouched.
 */
export async function login(username: string, password: string): Promise<SessionView> {
  await ensureCsrfToken();
  const body = JSON.stringify({ username, password });
  try {
    await requestJson<unknown>(SESSION_LOGIN_PATH, {
      baseUrl: SESSION_BASE_URL,
      method: 'POST',
      body,
    });
  } catch (error) {
    if (!isStaleCsrfTokenRefusal(error)) throw error;
    // The refusal may have rotated the cookie; re-reading it is what makes the
    // retry different from the attempt that just failed.
    const token = await ensureCsrfToken();
    if (!token) throw error;
    await requestJson<unknown>(SESSION_LOGIN_PATH, {
      baseUrl: SESSION_BASE_URL,
      method: 'POST',
      body,
      headers: { 'X-CSRFToken': token },
    });
  }
  return fetchSession();
}

/** Let the shell report a failed sign-out and re-read the server session. */
export async function logout(): Promise<void> {
  await ensureCsrfToken();
  await requestJson<unknown>(SESSION_LOGOUT_PATH, {
    baseUrl: SESSION_BASE_URL,
    method: 'POST',
    body: JSON.stringify({}),
  });
}

export { isAbortError };
