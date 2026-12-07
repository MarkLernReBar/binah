/**
 * Entitlements, derived from the session.
 *
 * The extracted Knowledge surfaces read two things out of an entitlements
 * payload:
 *
 * 1. `role` — `isAdminRole` decides whether Review/Brain management affordances
 *    are offered at all (`features/knowledge/brain/useWaitingBrainPages.ts`).
 * 2. `organization.id` — the tenant + actor + role segment every Brain/Wiki query
 *    key is scoped by, so two tenants never share a cache entry.
 *
 * Binah's backend publishes role and organization on the session endpoint
 * (`/api/session/` -> `{ username, role, organization }`), so this module
 * projects the session query (`useSession`) onto the entitlements contract
 * without issuing a second network request.
 *
 * The payload carries NO modules and NO feature map, because this product does
 * not sell modules. Every capability helper below therefore denies, which is the
 * null-object behaviour the extracted code already has while entitlements load.
 * The Knowledge endpoints remain the authority on what the operator may do.
 */
import { useQuery } from '@tanstack/react-query';
import type { EntitlementsPayload } from './backendContracts';
import { minimalEntitlements } from './entitlementsDefaults';
import { sessionQueryOptions, type SessionView } from './useSession';

/**
 * The session projected onto the entitlements contract.
 *
 * An anonymous session maps to the fail-closed null object rather than to an
 * administrator with an empty organization.
 */
export function entitlementsFromSession(session: SessionView | undefined): EntitlementsPayload {
  if (!session?.authenticated) return minimalEntitlements;
  return {
    organization: {
      id: session.organization.id,
      name: session.organization.name,
      // This contract publishes no plan name; the dash is the same
      // not-provided marker the null object carries.
      planName: '—',
    },
    role: session.role,
    engines: [],
    modules: [],
    features: {},
  };
}

/**
 * `select` keeps the query result a discriminated union (pending / error /
 * success), so the extracted call sites — `entitlements.isSuccess ?
 * entitlements.data.organization.id : null` — keep narrowing exactly as they did
 * against the original entitlements endpoint.
 */
export function useEntitlements() {
  return useQuery({
    ...sessionQueryOptions,
    select: (session: SessionView) => entitlementsFromSession(session),
  });
}

export function moduleEnabled(payload: EntitlementsPayload, moduleKey: string): boolean {
  return payload.modules.includes(moduleKey);
}

export function platformServiceEnabled(payload: EntitlementsPayload, serviceKey: string): boolean {
  return payload.platformServices?.includes(serviceKey) === true;
}

/**
 * Fails closed. An absent feature map denies; only an explicit `true` grants.
 */
export function navigationFeatureEnabled(
  payload: EntitlementsPayload,
  featureKey?: string
): boolean {
  return !featureKey || payload.features?.[featureKey] === true;
}

export function engineEnabled(payload: EntitlementsPayload, engineKey: string): boolean {
  return payload.engines.some(
    engine => engine.key === engineKey && (engine.readEnabled ?? engine.enabled)
  );
}

export function engineWriteEnabled(payload: EntitlementsPayload, engineKey: string): boolean {
  return payload.engines.some(
    engine => engine.key === engineKey && (engine.writeEnabled ?? engine.enabled)
  );
}

export function moduleAndEngineEnabled(
  payload: EntitlementsPayload,
  moduleKey: string,
  engineKey?: string,
  access: 'read' | 'write' = 'read'
): boolean {
  const engineAccess =
    !engineKey ||
    (access === 'write'
      ? engineWriteEnabled(payload, engineKey)
      : engineEnabled(payload, engineKey));
  return moduleEnabled(payload, moduleKey) && engineAccess;
}
