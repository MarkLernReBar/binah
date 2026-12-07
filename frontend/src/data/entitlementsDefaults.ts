import type { EntitlementsPayload } from './backendContracts';

/**
 * Fail-closed entitlements default: Home only, until the server returns access
 * decisions.
 *
 * This is a NULL OBJECT, not fixture data — an empty org placeholder with no
 * modules and no engines. It lives here rather than in platformFixture.ts so
 * that production code (entitlementsAdapter, AppShell) can depend on a safe
 * default without importing the demo-data module. That keeps the fixture-import
 * boundary clean with no allowlist: platformFixture.ts stays purely demo data.
 */
export const minimalEntitlements = {
  organization: {
    id: 'org_pending',
    name: 'Workspace',
    planName: '—',
  },
  engines: [],
  modules: [] as string[],
} satisfies EntitlementsPayload;
