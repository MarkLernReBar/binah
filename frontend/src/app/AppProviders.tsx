import { QueryClient, QueryClientProvider, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState, type ReactNode } from 'react';
import { ApiClientError, registerAuthorizationChangeHandler } from '@/data/apiClient';
import { SESSION_QUERY_KEY } from '@/data/useSession';

/**
 * One query cache for the product, with the two policies this surface needs and
 * nothing else:
 *
 * - `retry: 1` — a refused read is usually an answer, but one transient failure is
 *   worth a second attempt before an error panel.
 * - `refetchOnWindowFocus: false` — a focused tab must not re-read a Knowledge
 *   payload that an operator is reading.
 */
export function createAppQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: 1,
        refetchOnWindowFocus: false,
        staleTime: 30_000,
      },
      mutations: {
        retry: 0,
      },
    },
  });
}

/**
 * Drop every cached read except the session itself.
 *
 * Used at both ends of a session: a tab that signs out, and a tab that signs a
 * different operator in, must not be able to serve one tenant's Knowledge
 * payloads under another's session. Query keys are tenant-scoped already; this
 * removes the window between the session change and the next read.
 *
 * The session entry is kept because it is the query the shell is observing: it is
 * written explicitly by the caller (`setQueryData`) or refetched by the shell.
 */
export function resetTenantCache(queryClient: QueryClient): void {
  queryClient.removeQueries({
    predicate: query => query.queryKey[0] !== SESSION_QUERY_KEY[0],
  });
  queryClient.getMutationCache().clear();
}

/**
 * Session-level reaction to what the API layer reports.
 *
 * Two signals, two outcomes:
 *
 * 1. `401` on any request — the session is gone. Re-reading it is the only correct
 *    response; the shell then renders the sign-in page rather than an error.
 * 2. `403` that is not an auth error — the actor's authorization changed
 *    (`apiClient.notifyAuthorizationChange`). The role this shell displays and the
 *    admin affordances Knowledge derives from it are now stale, so the session
 *    query is invalidated; the next render re-reads the real role.
 */
function SessionFailureInterceptor() {
  const queryClient = useQueryClient();
  useEffect(() => {
    const cache = queryClient.getQueryCache();
    return cache.subscribe(event => {
      if (event.type !== 'updated' || event.action.type !== 'error') return;
      const error = event.action.error;
      if (!(error instanceof ApiClientError)) return;
      if (error.status === 401) {
        void queryClient.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
      }
    });
  }, [queryClient]);
  return null;
}

function AuthorizationChangeRelay() {
  const queryClient = useQueryClient();
  useEffect(
    () =>
      registerAuthorizationChangeHandler(() => {
        void queryClient.invalidateQueries({ queryKey: SESSION_QUERY_KEY });
      }),
    [queryClient]
  );
  return null;
}

export function AppProviders({ children }: { children: ReactNode }) {
  const [queryClient] = useState(createAppQueryClient);
  return (
    <QueryClientProvider client={queryClient}>
      <SessionFailureInterceptor />
      <AuthorizationChangeRelay />
      {children}
    </QueryClientProvider>
  );
}
