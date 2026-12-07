/**
 * Observable-surface registry.
 *
 * Scoped to the route-bound surface runtime the Knowledge reader uses to
 * register the currently open document.
 *
 * What is preserved, because `useRegisterKnowledgeDocument`
 * (`features/knowledge/wiki/companyBrainReaderState.ts`) depends on it:
 *
 * 1. A registration carries `selection` / `entityIds` / `surfaceState`, describes
 *    the route it was made for, and lives only while that route is current.
 * 2. A registration from a route that is no longer current is refused, and its
 *    cleanup cannot evict the newer registration.
 * 3. `stateVersion` rises on every commit, so a consumer can tell one surface
 *    state from the next.
 * 4. Without a registration the surface is empty — never a fallback document.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { useLocation } from 'react-router-dom';
import type { KnowledgeDocumentSelection } from '@/features/knowledge/wiki/companyBrainReaderState';

export const SURFACE_STATE_SCHEMA = 'binah.surface-state.v1' as const;

export type AgenticSurfaceValue =
  | string
  | number
  | boolean
  | null
  | AgenticSurfaceValue[]
  | { [key: string]: AgenticSurfaceValue };

export type AgenticSurfaceSelection = Record<string, AgenticSurfaceValue> & {
  knowledgeDocument?: KnowledgeDocumentSelection;
};

export type AgenticSurfaceState = Record<string, AgenticSurfaceValue>;

export type AgenticSurfaceContract = {
  schemaVersion: typeof SURFACE_STATE_SCHEMA;
  stateVersion: number;
  route: string;
  routeKey: string;
  entityIds: string[];
  selection: AgenticSurfaceSelection;
  surfaceState: AgenticSurfaceState;
};

export type SurfaceRegistration = {
  entityIds?: string[];
  selection?: AgenticSurfaceSelection;
  surfaceState?: AgenticSurfaceState;
};

type RouteBoundSurfaceRegistration = SurfaceRegistration & {
  route: string;
};

type AgenticSurfaceContextValue = {
  surface: AgenticSurfaceContract;
  registerSurfaceState: (registration: SurfaceRegistration, route?: string) => () => void;
};

const emptySurface: AgenticSurfaceContract = {
  schemaVersion: SURFACE_STATE_SCHEMA,
  stateVersion: 0,
  route: '',
  routeKey: 'unknown',
  entityIds: [],
  selection: {},
  surfaceState: {},
};

const AgenticSurfaceContext = createContext<AgenticSurfaceContextValue>({
  surface: emptySurface,
  registerSurfaceState: () => () => undefined,
});

function routeKeyFor(pathname: string): string {
  return (
    pathname
      .replace(/^\/+|\/+$/g, '')
      .replace(/[^a-zA-Z0-9]+/g, '-')
      .toLowerCase() || 'home'
  );
}

/**
 * The location a registration belongs to. A page that changes which document is
 * open without changing its pathname (the Brain reader does) must still register
 * a distinct surface, so the search string is part of the identity here.
 */
function registrationRoute(pathname: string, search: string): string {
  return pathname === '/knowledge' ? `${pathname}${search}` : pathname;
}

export function AgenticSurfaceProvider({ children }: { children: ReactNode }) {
  const location = useLocation();
  const routeIdentity = registrationRoute(location.pathname, location.search);
  const [registration, setRegistration] = useState<RouteBoundSurfaceRegistration | null>(null);
  const [stateVersion, setStateVersion] = useState(0);
  const currentRouteRef = useRef(routeIdentity);
  const previousRouteRef = useRef(routeIdentity);

  useLayoutEffect(() => {
    // A discarded render never reaches this commit-phase update, so a registrar
    // that omits an explicit route only ever sees the last committed pathname.
    currentRouteRef.current = routeIdentity;
  }, [routeIdentity]);

  useEffect(() => {
    if (previousRouteRef.current === routeIdentity) return;
    previousRouteRef.current = routeIdentity;
    // Route-local state fails closed: the previous page's selection must not
    // survive into the next route while that route registers its own state.
    // The read-time filter below performs the invalidation synchronously during
    // render; a child may already have registered the new route by the time this
    // effect flushes, so the registration is not cleared here.
    setStateVersion(version => version + 1);
  }, [routeIdentity]);

  const registerSurfaceState = useCallback((next: SurfaceRegistration, explicitRoute?: string) => {
    const route = explicitRoute ?? currentRouteRef.current;
    // A delayed effect or callback from an unmounted route must not replace a
    // newer current-route registration.
    if (route !== currentRouteRef.current) return () => undefined;
    const safe: RouteBoundSurfaceRegistration = {
      route,
      ...(next.entityIds !== undefined
        ? { entityIds: [...new Set(next.entityIds)].filter(Boolean).slice(0, 100) }
        : {}),
      selection: { ...(next.selection ?? {}) },
      surfaceState: { ...(next.surfaceState ?? {}) },
    };
    setRegistration(safe);
    setStateVersion(version => version + 1);
    return () => {
      setRegistration(current => {
        if (current !== safe) return current;
        setStateVersion(version => version + 1);
        return null;
      });
    };
  }, []);

  // React Router updates the pathname during render, before route-local effects
  // have cleaned up the previous page. Binding every registration to the location
  // that created it means that intermediate render can only expose an empty
  // surface, never the old page's facts under the new route.
  const currentRegistration = registration?.route === routeIdentity ? registration : null;

  const surface = useMemo<AgenticSurfaceContract>(
    () => ({
      schemaVersion: SURFACE_STATE_SCHEMA,
      stateVersion,
      route: location.pathname,
      routeKey: routeKeyFor(location.pathname),
      entityIds: currentRegistration?.entityIds ?? [],
      selection: currentRegistration?.selection ?? {},
      surfaceState: currentRegistration?.surfaceState ?? {},
    }),
    [currentRegistration, location.pathname, stateVersion]
  );

  return (
    <AgenticSurfaceContext.Provider value={{ surface, registerSurfaceState }}>
      {children}
    </AgenticSurfaceContext.Provider>
  );
}

export function useAgenticSurface(): AgenticSurfaceContextValue {
  return useContext(AgenticSurfaceContext);
}
