/** Project the server’s authenticated actor and workspace into the Knowledge UI. */
import { useQuery } from '@tanstack/react-query';
import {
  deriveDisplayName,
  deriveFullName,
  deriveInitials,
  type SessionIdentityView,
} from './sessionIdentityAdapter';
import { sessionQueryOptions, type SessionView } from './useSession';

/** No facts: the profile is "not loaded" for the display-zone rule. */
export const NO_IDENTITY: SessionIdentityView = {
  displayName: null,
  fullName: null,
  initials: null,
  avatarUrl: null,
  organizationName: null,
  userId: null,
  timezone: null,
};

/** The session projected onto the identity view the UI already consumes. */
export function identityFromSession(session: SessionView | undefined): SessionIdentityView {
  if (!session?.authenticated) return NO_IDENTITY;
  const user = { username: session.username };
  const fullName = deriveFullName(user);
  return {
    displayName: deriveDisplayName(user),
    fullName,
    initials: deriveInitials(fullName),
    avatarUrl: null,
    organizationName: session.organization.name,
    userId: session.user_id,
    timezone: null,
  };
}

export function useSessionIdentity() {
  return useQuery({
    ...sessionQueryOptions,
    select: (session: SessionView): SessionIdentityView => identityFromSession(session),
  });
}
