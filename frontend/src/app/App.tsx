/**
 * The signed-in shell.
 *
 * Three states, and each one is the answer the session gave:
 *
 *   read pending      -> "Checking your session…" (never a signed-in frame)
 *   read failed       -> the error, with a retry (never a fabricated account)
 *   unauthenticated   -> the sign-in page
 *   authenticated     -> the product, with tenant and role read back in the header
 *
 * The chrome is deliberately small: a single row of the surfaces this product
 * ships, with Sources offered only to the role that route requires. What the shell does owe the
 * extracted page is the layout contract `KnowledgeWorkspace.css` was measured
 * against — a 68px header, a main element padded by `--rb-main-gutter`, and a
 * deeper bottom gutter — because the page gives that padding back with negative
 * margins to fill main's content box.
 */
import { useCallback, useState, type CSSProperties, type ReactNode } from 'react';
import { Navigate, NavLink, Route, Routes } from 'react-router-dom';
import '@/app/app.css';
import { useCompactShell } from '@/app/useCompactShell';
import { KNOWLEDGE_PATH } from '@/app/routes';
import { useQueryClient } from '@tanstack/react-query';
import { useEntitlements } from '@/data/useEntitlements';
import { resetTenantCache } from '@/app/AppProviders';
import { useSessionIdentity } from '@/data/useSessionIdentity';
import { useSession } from '@/data/useSession';
import { isAdminRole } from '@/features/knowledge/brain/useWaitingBrainPages';
import { KnowledgeWorkspace } from '@/features/knowledge/KnowledgeWorkspace';
import { LoginPage } from '@/features/auth/LoginPage';
import { readThrownErrorMessage } from '@/data/httpErrors';
import { logout } from '@/data/session';
import { Button, Pill } from '@/design-system';
import { AgenticSurfaceProvider } from '@/data/agenticSurface';

import BinahAssistantScreen from '@/binah-assistant';
import { TrainerScreen } from '@/binah-trainer/TrainerScreen';
import { SourcesPage } from '@/sources/SourcesPage';
import { SOURCES_PATH } from '@/sources/sourcesRoutes';

export function App() {
  const session = useSession();

  if (session.isPending) {
    return (
      <div className="binah-boot" data-testid="session-checking">
        <p className="rb-type-body">Checking your session…</p>
      </div>
    );
  }

  if (session.isError) {
    return (
      <div className="binah-boot" data-testid="session-error">
        <div className="binah-boot__panel">
          <h1 className="rb-type-title-sm">Could not check your session</h1>
          <p className="rb-type-body-sm" role="alert">
            {readThrownErrorMessage(session.error, 'The server did not answer the session check.')}
          </p>
          <Button label="Try again" icon="refresh" onClick={() => void session.refetch()} />
        </div>
      </div>
    );
  }

  if (!session.data?.authenticated) {
    return <LoginPage />;
  }

  return (
    <AppShell>
      <Routes>
        <Route path={KNOWLEDGE_PATH} element={<KnowledgeWorkspace />} />
        <Route path="/ask" element={<BinahAssistantScreen />} />
        <Route path="/trainer" element={<TrainerScreen />} />
        <Route path={SOURCES_PATH} element={<SourcesPage />} />
        <Route path="*" element={<Navigate to={KNOWLEDGE_PATH} replace />} />
      </Routes>
    </AppShell>
  );
}

function AppShell({ children }: { children: ReactNode }) {
  const queryClient = useQueryClient();
  const compactNavigation = useCompactShell(900);
  const identity = useSessionIdentity().data;
  const entitlements = useEntitlements().data;
  const [signingOut, setSigningOut] = useState(false);
  const [signOutError, setSignOutError] = useState<string | null>(null);
  const session = useSession();

  const mainGutter = compactNavigation ? 'var(--rb-space-lg)' : 'var(--rb-space-2xl)';
  const mainGutterBottom = compactNavigation
    ? mainGutter
    : 'calc(var(--rb-space-2xl) + var(--rb-space-2xl) + var(--rb-space-2xl) + env(safe-area-inset-bottom))';

  const signOut = useCallback(async () => {
    setSigningOut(true);
    setSignOutError(null);
    try {
      await logout();
    } catch (error) {
      // The follow-up session read decides whether the operator is still signed
      // in; this message only says the request failed.
      setSignOutError(readThrownErrorMessage(error, 'Sign-out failed.'));
    } finally {
      setSigningOut(false);
      const after = await session.refetch();
      if (!after.data?.authenticated) resetTenantCache(queryClient);
    }
  }, [queryClient, session]);

  const role = entitlements?.role ?? '';
  const organizationName = entitlements?.organization.name ?? identity?.organizationName ?? null;
  const username = identity?.fullName ?? null;

  return (
    <div className="binah-shell">
      <header className="binah-chrome">
        <a className="binah-chrome__brand" href={KNOWLEDGE_PATH}>
          Binah
        </a>
        <nav className="binah-chrome__nav" aria-label="Primary">
          <NavLink className="binah-chrome__nav-link" to={KNOWLEDGE_PATH}>Company Brain</NavLink>
          <NavLink className="binah-chrome__nav-link" to="/ask">Ask Binah</NavLink>
          <NavLink className="binah-chrome__nav-link" to="/trainer">Trainer</NavLink>
          {/* Sources shares selected material with the workspace, so the link is
              offered only to the role the route itself requires. */}
          {isAdminRole(role) ? (
            <NavLink className="binah-chrome__nav-link" to={SOURCES_PATH}>
              Sources
            </NavLink>
          ) : null}
        </nav>
        <div className="binah-chrome__account">
          {organizationName ? (
            <span className="binah-chrome__org" data-testid="session-organization">
              {organizationName}
            </span>
          ) : null}
          {role ? (
            <span data-testid="session-role">
              <Pill label={isAdminRole(role) ? `${role} · can review` : role} tone="neutral" />
            </span>
          ) : null}
          {username ? (
            <span className="binah-chrome__user" data-testid="session-username">
              {username}
            </span>
          ) : null}
          <Button
            label={signingOut ? 'Signing out…' : 'Sign out'}
            variant="ghost"
            size="sm"
            icon="none"
            layout="unstyled"
            className="binah-chrome__signout"
            onClick={() => void signOut()}
            status={signingOut ? 'loading' : 'idle'}
            data-testid="session-signout"
          />
        </div>
      </header>
      {signOutError ? (
        <p className="binah-chrome__error" role="alert">
          {signOutError}
        </p>
      ) : null}
      <main
        className="binah-main"
        style={
          {
            '--rb-main-gutter': mainGutter,
            '--rb-main-gutter-bottom': mainGutterBottom,
          } as CSSProperties
        }
      >
        <AgenticSurfaceProvider>{children}</AgenticSurfaceProvider>
      </main>
    </div>
  );
}
