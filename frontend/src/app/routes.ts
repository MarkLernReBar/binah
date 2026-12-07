/**
 * Binah shell route registry.
 *
 * Exposes the two route helpers the Knowledge surface calls (`routeById`,
 * `routeAvailable`) for the standalone Binah route set.
 *
 * Why it still exists: a Knowledge source row can carry a server-issued
 * `owner_action` (`organization_knowledge/views.py::_source_owner_action`), which
 * names a route id on THIS product. `KnowledgeWorkspace.ownerActionPath` resolves
 * that id here and refuses anything the registry does not contain, so a source
 * owned by a surface Binah does not ship stays a plain row instead of a link.
 * Binah ships the Knowledge surface only; Research and Integrations owner actions
 * therefore resolve to `undefined` and render no button.
 *
 * `routeAvailable` is the original decision function: a route is available when
 * its navigation feature, module and engine (or platform service) are granted.
 * The entitlements payload Binah derives from `/api/session/` carries no modules
 * and no feature map, so this fails closed for every route — the same null-object
 * behaviour the extracted code has while entitlements are unloaded.
 */
import type { EntitlementsPayload } from '@/data/backendContracts';
import {
  moduleAndEngineEnabled,
  navigationFeatureEnabled,
  platformServiceEnabled,
} from '@/data/useEntitlements';

export type AppRoute = 'knowledge';

export type ShellRouteDefinition = {
  id: AppRoute;
  path: string;
  label: string;
  moduleKey?: string;
  engineKey?: string;
  navigationFeatureKey?: string;
  platformServiceKey?: string;
};

export const KNOWLEDGE_PATH = '/knowledge';

export const appRoutes: ShellRouteDefinition[] = [
  {
    id: 'knowledge',
    path: KNOWLEDGE_PATH,
    label: 'Company Brain',
    platformServiceKey: 'organization_knowledge',
  },
];

/**
 * Route lookup by the server's `route_id`. Unknown ids answer `undefined`, never
 * a fallback route: a source row must not point at a page this product lacks.
 */
export const routeById: Record<string, ShellRouteDefinition | undefined> = Object.fromEntries(
  appRoutes.map(route => [route.id, route])
);

export function routeAvailable(
  entitlements: EntitlementsPayload,
  route: Pick<
    ShellRouteDefinition,
    'id' | 'moduleKey' | 'engineKey' | 'navigationFeatureKey' | 'platformServiceKey'
  >
): boolean {
  return (
    navigationFeatureEnabled(entitlements, route.navigationFeatureKey) &&
    (route.platformServiceKey
      ? platformServiceEnabled(entitlements, route.platformServiceKey)
      : moduleAndEngineEnabled(entitlements, route.moduleKey ?? route.id, route.engineKey))
  );
}
