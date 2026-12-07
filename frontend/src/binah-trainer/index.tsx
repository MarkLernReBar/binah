/**
 * Entrypoint for the AI Trainer screen.
 *
 * DEFAULT EXPORT, NO PROPS, NO HOST PROVIDERS. A route in this product mounts it
 * as ``const TrainerScreen = lazy(() => import('@/binah-trainer'))`` and renders
 * ``<TrainerScreen />`` — nothing else. That is why this module supplies its own
 * ``QueryClient``: the trainer must render inside the app shell AND in a bare
 * test harness, and a screen that silently depended on an ambient provider would
 * fail the second case with a hook error rather than a message.
 *
 * THE CLIENT IS A MODULE SINGLETON. One per page load, created lazily so an
 * import with no render costs nothing. ``staleTime`` is per-query (see
 * ``useTrainer.ts``), so this client sets only the retry policy it can justify:
 * one retry, because every trainer read is idempotent and a transient 5xx during
 * a rolling deploy should not become an error panel.
 *
 * SESSION AND CSRF are the shared client's job (``@/data/apiClient``), not this
 * file's: same-origin relative paths, ``credentials: 'include'``, and
 * ``X-CSRFToken`` echoed from Django's cookie on every unsafe method.
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import { TrainerScreen } from './TrainerScreen';

let trainerQueryClient: QueryClient | null = null;

/**
 * The client whole-page readers and tests reach for. Exported because a module
 * singleton cache outlives a single render: a test that does not clear it reads
 * the previous case's data, and a suite that passes for that reason proves
 * nothing (the source's ``appQueryClient.clear()`` exists for the same reason).
 */
export function getTrainerQueryClient(): QueryClient {
  if (trainerQueryClient === null) {
    trainerQueryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: 1, refetchOnWindowFocus: false },
        mutations: { retry: 0 },
      },
    });
  }
  return trainerQueryClient;
}

export function TrainerScreenEntrypoint() {
  return (
    <QueryClientProvider client={getTrainerQueryClient()}>
      <TrainerScreen />
    </QueryClientProvider>
  );
}

export default TrainerScreenEntrypoint;

export { TrainerScreen, wireChoiceForScreenSide } from './TrainerScreen';
export * from './adapters';
export * from './api';
export * from './contracts';
export * from './useTrainer';
