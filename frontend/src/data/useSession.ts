/**
 * The session read — one query, one cache entry, every consumer.
 *
 * `useEntitlements` (role + organization, for Knowledge admin affordances) and
 * `useSessionIdentity` (display name for the shell and the date-zone rule) are
 * both `select` projections of THIS query, so a signed-in page makes one session
 * request and both views of it stay consistent by construction.
 *
 * NOTHING is inferred here. The read is the backend's answer: an unauthenticated
 * session is `{ authenticated: false }`, and a failed read is an error — never a
 * fabricated identity.
 */
import { useQuery } from '@tanstack/react-query';
import { fetchSession, type SessionView } from './session';

export const SESSION_QUERY_KEY = ['session'] as const;

/**
 * The one set of options every session projection shares. `useEntitlements` and
 * `useSessionIdentity` spread this and add `select`, so all three hooks observe
 * the SAME cache entry and the same in-flight request: a signed-in page makes one
 * `/api/session/` call, not three.
 */
export const sessionQueryOptions = {
  queryKey: SESSION_QUERY_KEY,
  queryFn: ({ signal }: { signal: AbortSignal }) => fetchSession({ signal }),
  // A session answer is stable for a working day; the shell re-reads it after a
  // sign-in, a sign-out, and a refused mutation (see AppProviders), which are
  // the only moments it can change under this tab.
  staleTime: 300_000,
  // A refused session is an answer, not a transient failure: retrying a 401 only
  // delays the sign-in page.
  retry: false,
  refetchOnWindowFocus: false,
} as const;

export function useSession() {
  return useQuery(sessionQueryOptions);
}

export type { SessionView };
