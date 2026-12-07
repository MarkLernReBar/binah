import { describe, expect, it } from 'vitest';
import { entitlementsFromSession, navigationFeatureEnabled } from './useEntitlements';
import { identityFromSession, NO_IDENTITY } from './useSessionIdentity';
import { ANONYMOUS_SESSION, type SessionView } from './session';
import { brainQueueScopeKey, isAdminRole } from '@/features/knowledge/brain/useWaitingBrainPages';

const SIGNED_IN: SessionView = {
  authenticated: true,
  user_id: '17',
  username: 'jane.doe',
  role: 'admin',
  organization: { id: 'org_42', name: 'Northwind' },
};

const SIGNED_IN_NON_ADMIN: SessionView = { ...SIGNED_IN, role: 'user' };

describe('entitlementsFromSession', () => {
  it('carries the organization id and role the Knowledge query keys are scoped by', () => {
    expect(entitlementsFromSession(SIGNED_IN)).toMatchObject({
      organization: { id: 'org_42', name: 'Northwind' },
      role: 'admin',
    });
  });

  it('keeps the admin check working from the session role', () => {
    expect(isAdminRole(entitlementsFromSession(SIGNED_IN).role)).toBe(true);
    expect(isAdminRole(entitlementsFromSession(SIGNED_IN_NON_ADMIN).role)).toBe(false);
  });

  it('denies capabilities the session contract does not grant', () => {
    const payload = entitlementsFromSession(SIGNED_IN);
    expect(payload.modules).toEqual([]);
    expect(navigationFeatureEnabled(payload, 'anything')).toBe(false);
    expect(navigationFeatureEnabled(payload, undefined)).toBe(true);
  });

  it('projects a signed-out session onto the fail-closed null object', () => {
    const payload = entitlementsFromSession(ANONYMOUS_SESSION);
    expect(payload.organization.id).toBe('org_pending');
    expect(payload.role).toBeUndefined();
    expect(payload.modules).toEqual([]);
  });
});

describe('identityFromSession', () => {
  it('derives the display name from the username without inventing anything else', () => {
    expect(identityFromSession(SIGNED_IN)).toEqual({
      displayName: 'jane.doe',
      fullName: 'jane.doe',
      initials: 'J',
      avatarUrl: null,
      organizationName: 'Northwind',
      userId: '17',
      timezone: null,
    });
  });

  it('scopes the review queue to the signed-in user, workspace and role', () => {
    const identity = identityFromSession(SIGNED_IN);
    expect(brainQueueScopeKey({ userId: identity.userId, organizationId: 'org_42', role: 'admin' }))
      .toBe('org_42:17:admin');
  });

  it('keeps an email-shaped username out of the display name', () => {
    const identity = identityFromSession({ ...SIGNED_IN, username: 'jane@northwind.example' });
    expect(identity.displayName).toBe('jane');
  });

  it('resolves the empty identity for a signed-out session rather than failing', () => {
    expect(identityFromSession(ANONYMOUS_SESSION)).toEqual(NO_IDENTITY);
    expect(identityFromSession(undefined)).toEqual(NO_IDENTITY);
  });
});
