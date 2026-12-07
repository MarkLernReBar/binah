import { isAuthError, readApiErrorMessage } from '@/data/httpErrors';

/** Observational only: raw authenticated profile identity, never a display/cache inference. */
type ReportingIdentityHandler = (organizationId: string | null) => void;
let reportingIdentityHandler: ReportingIdentityHandler | null = null;
let reportingIdentityGeneration = 0;
const ORGANIZATION_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function notifyReportingIdentity(organizationId: string | null): void {
  try {
    reportingIdentityHandler?.(organizationId);
  } catch {
    /* Reporting cannot change an API result. */
  }
}

export function registerReportingIdentityHandler(handler: ReportingIdentityHandler): () => void {
  reportingIdentityGeneration += 1;
  reportingIdentityHandler = handler;
  notifyReportingIdentity(null);
  return () => {
    if (reportingIdentityHandler === handler) {
      notifyReportingIdentity(null);
      reportingIdentityHandler = null;
      reportingIdentityGeneration += 1;
    }
  };
}

/**
 * Did this rejection mean the REQUEST was aborted (by a caller-supplied
 * `AbortSignal`, or by a timeout controller that aborted the same fetch) rather
 * than that it failed?
 *
 * `requestJson` forwards every `RequestInit` member — `signal` included — into
 * its `fetch` call, so abort-aware callers already get real request cancellation
 * through the one client; this helper is the one place that RECOGNIZES the
 * resulting rejection, so no caller re-derives the DOMException shape. The
 * string-keyed branch covers environments (older jsdom, polyfilled fetch) where
 * the rejection is a plain object with an `AbortError` name rather than a
 * DOMException instance.
 */
export function isAbortError(error: unknown): boolean {
  return (
    (error instanceof DOMException && error.name === 'AbortError') ||
    (typeof error === 'object' &&
      error !== null &&
      (error as { name?: unknown }).name === 'AbortError')
  );
}

/** A deadline armed by `createRequestDeadline` for exactly one request. */
export type RequestDeadline = {
  signal: AbortSignal;
  /** Disarms the deadline. Idempotent, and safe after the abort already fired. */
  dispose: () => void;
};

/**
 * A deadline for one request: an `AbortSignal` that aborts `timeoutMs` from
 * now, plus `dispose()` to disarm it the moment the request settles.
 *
 * `requestJson` forwards the returned `signal` verbatim (it forwards every
 * `RequestInit` member), so at the deadline the request is genuinely torn
 * down — the stalled fetch AND its body read — rather than abandoned, and the
 * rejection that surfaces is the abort `isAbortError` recognizes. Callers
 * `dispose()` in a `finally`, so a request that settles normally is never
 * aborted afterwards.
 *
 * This is the shared form of the abort-bounded read first written inline in
 * `loadReportingConfiguration`. A deadline is REQUIRED for anything awaited
 * before first paint (`probeSessionState`): without one, a request that never
 * settles — an ECS task drained mid-deploy holds the socket open, with no
 * response and no network error — holds the boot skeleton forever.
 */
export function createRequestDeadline(timeoutMs: number): RequestDeadline {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  return {
    signal: controller.signal,
    dispose: () => clearTimeout(timer),
  };
}

/**
 * Parses a `Retry-After` header into seconds, or null. The header is
 * delta-seconds on every route this client calls (the Sync-now rate limit,
 * spec 6.5.5); an HTTP-date form is not used by this backend and answers
 * null rather than a wrong count. Zero and negative values answer null: a
 * `Retry-After: 0` names no wait, and the caller must not show "try again in
 * 0 seconds" for what is really an absent limit.
 */
export function parseRetryAfterSeconds(value: string | null): number | null {
  if (value === null) return null;
  const seconds = Number(value.trim());
  if (!Number.isInteger(seconds) || seconds <= 0) return null;
  return seconds;
}

export class ApiClientError extends Error {
  status: number;
  payload: unknown;
  /**
   * W3C `traceparent` echoed by the backend response, captured for support
   * correlation (OTel Phase 1). Null when the backend did not emit the header
   * — which is the default dormant state — so this is inert until it ships.
   */
  traceparent: string | null;
  /**
   * `Retry-After` in seconds when the backend sent one (a 429 rate limit),
   * else null — the additive-field precedent `traceparent` set. The Sync-now
   * card (spec 6.5.5) surfaces this honestly instead of guessing a wait.
   */
  retryAfterSeconds: number | null;

  constructor(
    message: string,
    status: number,
    payload: unknown,
    traceparent: string | null = null,
    retryAfterSeconds: number | null = null
  ) {
    super(message);
    this.name = 'ApiClientError';
    this.status = status;
    this.payload = payload;
    this.traceparent = traceparent;
    this.retryAfterSeconds = retryAfterSeconds;
  }
}

/**
 * The entitlements read path — the one request the 403 interceptor below must
 * never react to. See `notifyAuthorizationChange` for why (`AuthGate` keeps the
 * `['entitlements']` query mounted and ACTIVE on its own 403 branch, so
 * reacting to a 403 raised BY that query would spin
 * invalidate -> refetch -> 403 -> invalidate without bound).
 *
 * Exported so `useEntitlements.fetchEntitlements` and this interceptor name one
 * string rather than two literals that can drift apart. The other copy of this
 * path is `SESSION_PROBE_PATH` at `frontend/src/features/auth/authProbe.ts`,
 * deliberately left alone: its callers (`devAuth`) name the probe path through
 * that module's own constant, and the probe may move to a dedicated `/auth/me`
 * endpoint without changing this interceptor's exclusion. Recorded here so the
 * duplication is visible rather than silent.
 */
export const ENTITLEMENTS_REQUEST_PATH = '/me/entitlements/';

export type AuthorizationChangeContext = {
  /** Normalized request path (leading slash, query and fragment stripped). */
  path: string;
  status: number;
};

/**
 * Observer notified when a response says this actor's AUTHORIZATION changed.
 * May return a promise; while it is pending, further notifications are
 * suppressed so a burst of parallel 403s coalesces into one refetch.
 */
export type AuthorizationChangeHandler = (
  context: AuthorizationChangeContext
) => void | Promise<unknown>;

let authorizationChangeHandler: AuthorizationChangeHandler | null = null;
let authorizationChangeInFlight: Promise<unknown> | null = null;

/**
 * Registration seam for the authorization-change observer.
 *
 * DIRECTION IS DELIBERATE: this module imports nothing from `@/app`. The cache
 * that has to be invalidated lives there (`appQueryClient`), so `AppProviders`
 * pushes a handler down here at startup instead. Unregistered — pre-auth, and
 * every unit test that does not import `AppProviders` — the interceptor is a
 * no-op.
 *
 * One slot, so registration is idempotent: registering again replaces the
 * handler rather than accumulating observers. Returns an unregister function
 * that only clears the slot if it still holds the handler it registered.
 */
export function registerAuthorizationChangeHandler(
  handler: AuthorizationChangeHandler
): () => void {
  authorizationChangeHandler = handler;
  return () => {
    if (authorizationChangeHandler === handler) {
      authorizationChangeHandler = null;
      authorizationChangeInFlight = null;
    }
  };
}

/** Leading slash, query and fragment stripped — for path comparison only. */
function normalizeRequestPath(path: string): string {
  const withLeadingSlash = path.startsWith('/') ? path : `/${path}`;
  return withLeadingSlash.split(/[?#]/)[0];
}

/**
 * 403 interceptor. Fires the registered observer when — and only when — a
 * refused response means AUTHORIZATION CHANGED for this actor.
 *
 * Four things it deliberately does not do:
 *
 * 1. It never reacts to a 403 on `ENTITLEMENTS_REQUEST_PATH`. That request IS
 *    the entitlements query, kept mounted and active by `AuthGate`'s 403
 *    branch; reacting to it is an unbounded invalidate/refetch loop, and
 *    react-query's `retry: 1` does not bound it because each cycle is a fresh
 *    invalidation rather than a retry.
 * 2. It never reacts to a CSRF-shaped 403. That means the SESSION is gone, not
 *    that authorization changed, and re-reading entitlements would only fail
 *    the same way. The distinction is delegated to `isAuthError` rather than
 *    re-derived here.
 * 3. It never lets the observer change what the caller sees. A handler that
 *    throws is swallowed; the caller still gets its `ApiClientError`.
 * 4. It never awaits. The observer runs alongside the rejection, so no request
 *    is slowed by a background refetch.
 */
function notifyAuthorizationChange(path: string, status: number, payload: unknown): void {
  if (status !== 403) {
    return;
  }
  const handler = authorizationChangeHandler;
  if (!handler) {
    return;
  }
  if (normalizeRequestPath(path) === ENTITLEMENTS_REQUEST_PATH) {
    return;
  }
  if (isAuthError(payload, status)) {
    return;
  }
  if (authorizationChangeInFlight) {
    return;
  }

  let settled: Promise<unknown>;
  try {
    settled = Promise.resolve(handler({ path: normalizeRequestPath(path), status }));
  } catch {
    return;
  }
  authorizationChangeInFlight = settled;
  void settled
    .catch(() => undefined)
    .finally(() => {
      if (authorizationChangeInFlight === settled) {
        authorizationChangeInFlight = null;
      }
    });
}

type RequestOptions = RequestInit & {
  baseUrl?: string;
};

const CSRF_COOKIE_NAME = 'csrftoken';
const CSRF_SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS', 'TRACE']);

/**
 * Reads Django's CSRF cookie so cookie-authenticated (session) mutations can
 * echo it back as `X-CSRFToken`. Returns null when unavailable (SSR, bearer
 * path with no cookie) — in which case no header is added.
 */
export function readCsrfToken(): string | null {
  if (typeof document === 'undefined' || !document.cookie) {
    return null;
  }
  for (const part of document.cookie.split(';')) {
    const [rawName, ...rawValue] = part.trim().split('=');
    if (rawName === CSRF_COOKIE_NAME) {
      return decodeURIComponent(rawValue.join('='));
    }
  }
  return null;
}

function isMutatingMethod(method: string | undefined): boolean {
  return !CSRF_SAFE_METHODS.has((method ?? 'GET').toUpperCase());
}

/**
 * The one fetch home for the data layer. Abort-aware: any `signal` passed in
 * `options` is forwarded into the underlying `fetch` verbatim (it is part of the
 * `...init` spread below), so a caller can cancel a request for real — a timed
 *-out call rejects while the socket is genuinely torn down, not merely ignored.
 * Recognize the resulting rejection with `isAbortError`.
 */
export async function requestJson<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { baseUrl = '/api/v1', headers, ...init } = options;
  // Relative API paths only. requestJson attaches the session cookie
  // (credentials: 'include') and CSRF token, so an absolute or protocol-relative
  // URL here would be a cross-origin cookie/CSRF leak vector. Reject any scheme
  // (`http:`, `javascript:`, `data:`, …) and protocol-relative (`//host`) input;
  // callers must pass a same-origin path.
  if (/^[a-z][a-z0-9+.-]*:/i.test(path) || path.startsWith('//')) {
    throw new Error(`requestJson only accepts relative API paths, got: ${path}`);
  }
  const url = `${baseUrl}${path.startsWith('/') ? path : `/${path}`}`;

  const csrfHeader: Record<string, string> = {};
  if (isMutatingMethod(init.method)) {
    const token = readCsrfToken();
    if (token) {
      csrfHeader['X-CSRFToken'] = token;
    }
  }

  const canonical = baseUrl === '/api/v1';
  const method = (init.method ?? 'GET').toUpperCase();
  const profileRead = canonical && method === 'GET' && path === '/auth/profiles/me/';
  const transition =
    canonical &&
    method === 'POST' &&
    ['/auth/login/', '/auth/password/', '/auth/logout/', '/auth/callback/'].includes(path);
  if (profileRead || transition) {
    reportingIdentityGeneration += 1;
    notifyReportingIdentity(null);
  }
  const identityGeneration = reportingIdentityGeneration;

  const response = await fetch(url, {
    ...init,
    // Cookie session mode: send the session/CSRF cookies. Harmless while the
    // bearer path still rides (dual-mode); tokens ignore credentials.
    credentials: 'include',
    headers: {
      Accept: 'application/json',
      ...(init.body instanceof FormData ? {} : { 'Content-Type': 'application/json' }),
      ...csrfHeader,
      ...headers,
    },
  });

  const contentType = response.headers.get('content-type') || '';
  let payload: unknown;
  let jsonParseFailed = false;
  if (contentType.includes('application/json')) {
    try {
      payload = await response.json();
    } catch (error) {
      // The request deadline can fire while the body is still streaming: the
      // headers settled but the body never finished (a task drained mid-deploy
      // holds the socket). That rejection IS the abort, and swallowing it here
      // would hand callers the status the stalled response happened to carry —
      // a stalled 401 body then reads as "your session expired" instead of
      // "no verdict reached".
      if (isAbortError(error)) {
        throw error;
      }
      // A declared-JSON body that will not parse must not lose the HTTP
      // status: callers classify transient 5xx failures (rolling deploys serve
      // junk bodies) differently from a broken 2xx upstream, and a bare parse
      // error carries no status to classify on.
      jsonParseFailed = true;
      payload = null;
    }
  } else {
    payload = await response.text();
  }

  if (canonical && !response.ok && isAuthError(payload, response.status)) {
    reportingIdentityGeneration += 1;
    notifyReportingIdentity(null);
  }
  if (!response.ok) {
    // OTel Phase 1: capture the backend's trace id (dormant — usually absent, so
    // null) so support can correlate a failure. Read only on the error path; the
    // success return value and its headers are left untouched. The Sync-now
    // rate limit (spec 6.5.5) rides the same error path as Retry-After seconds.
    const traceparent = response.headers.get('traceparent');
    const retryAfterSeconds = parseRetryAfterSeconds(response.headers.get('Retry-After'));
    notifyAuthorizationChange(path, response.status, payload);
    throw new ApiClientError(
      readApiErrorMessage(payload, response.status),
      response.status,
      payload,
      traceparent,
      retryAfterSeconds
    );
  }

  if (jsonParseFailed) {
    // Reject instead of returning null: a 2xx with an unreadable body is a
    // broken upstream, and the status rides along so classifiers can say so.
    throw new ApiClientError(
      `The server response could not be read (HTTP ${response.status}).`,
      response.status,
      payload,
      response.headers.get('traceparent')
    );
  }

  if (profileRead && identityGeneration === reportingIdentityGeneration) {
    const organizationId =
      payload && typeof payload === 'object'
        ? (payload as { organization?: { id?: unknown } }).organization?.id
        : null;
    notifyReportingIdentity(
      typeof organizationId === 'string' && ORGANIZATION_UUID.test(organizationId)
        ? organizationId.toLowerCase()
        : null
    );
  }
  return payload as T;
}
