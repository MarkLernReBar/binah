import '@testing-library/jest-dom/vitest';
import { http, HttpResponse } from 'msw';
import { setupServer } from 'msw/node';
import { afterAll, afterEach, beforeAll } from 'vitest';
import { readerHandlers } from '@/features/knowledge/wiki/companyBrainReaderFixtures';

/**
 * Pin the worker timezone so date assertions are host-independent.
 *
 * The extracted Knowledge surfaces format claim and revision instants, and the
 * `America/New_York` pin is the zone the original suite was written against. The
 * env var is set before any test module evaluates, which is when Intl reads it.
 */
const nodeProcess = (globalThis as { process?: { env: Record<string, string | undefined> } })
  .process;
if (nodeProcess) {
  nodeProcess.env.TZ = 'America/New_York';
}

/** The signed-in session a rendered Knowledge surface sees in tests. */
export const TEST_SESSION = {
  authenticated: true,
  user_id: '7',
  username: 'test.operator',
  role: 'admin',
  organization: { id: 'org_test_tenant', name: 'Test Organization' },
} as const;

/**
 * One MSW server for the suite, answering the two endpoints every rendered page
 * reaches for:
 *
 * - `/api/session/` and its login/logout siblings, so the identity and
 *   entitlements projections settle as a signed-in administrator;
 * - the Company Brain catalog/reader/graph reads, from the Knowledge fixtures
 *   (`companyBrainReaderFixtures`), which the extracted reader tests were written
 *   against.
 *
 * These are TEST doubles for real endpoints. Nothing here is imported by the
 * application: `src/tests/` is excluded from the app build and typechecked only
 * by the test project.
 */
export const testMswServer = setupServer(
  http.get('*/api/session/', () => HttpResponse.json(TEST_SESSION)),
  http.post('*/api/session/login/', () => HttpResponse.json(TEST_SESSION)),
  http.post('*/api/session/logout/', () => new HttpResponse(null, { status: 204 })),
  ...readerHandlers().handlers
);

beforeAll(() => testMswServer.listen({ onUnhandledRequest: 'bypass' }));
afterEach(() => testMswServer.resetHandlers());
afterAll(() => testMswServer.close());
