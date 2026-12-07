/**
 * The display-identity contract.
 *
 * Extracted from `frontend/src/data/sessionIdentityAdapter.ts`, which mapped the
 * whole `/auth/profiles/me/` profile row (nested user, half a dozen timezone
 * facts) onto the identity view the UI consumes. Binah has no profile endpoint:
 * the session is the identity source, so the profile-payload types and the two
 * payload mappers are not copied. What remains is what the UI actually depends
 * on, verbatim:
 *
 * - `SessionIdentityView`, the shape every component reads;
 * - `SessionTimeZoneFacts`, the zone record `useDisplayTimeZone` understands
 *   (`null` from the session means "not loaded", which is a supported state);
 * - the ordered display-name chain (`deriveDisplayName` → `deriveFullName` →
 *   `deriveInitials`), unchanged, including the JIT sentinel guard that keeps a
 *   generated `user`/`user-2` username from being shown as a person's name.
 *
 * `useSessionIdentity` (`src/data/useSessionIdentity.ts`) feeds it from
 * `/api/session/`.
 */

export type SessionTimeZoneFacts = {
  /** The profile row's own id, for the own-profile PATCH (spec 6.5.3). */
  profileId: string | null;
  /**
   * The EFFECTIVE display preference: the server's `effective_date_display_zone`,
   * else the own choice, else the organization default, else `working`.
   */
  dateDisplayZone: 'working' | 'device';
  /** The viewer's own display choice, or null while the organization default applies. */
  ownDateDisplayZone: 'working' | 'device' | null;
  /** The organization default for "Show dates in", or null when the payload names none. */
  organizationDateDisplayZoneDefault: 'working' | 'device' | null;
  /** The resolver-owned working zone (spec 6.5.2); falls back to the org zone server-side. */
  effectiveWorkingTimezone: string | null;
  effectiveTimezoneSource: string | null;
  /** A zone set by hand (spec 6.5.3 `timezone`); null means "not set manually". */
  manualTimezone: string | null;
  /** The stored source choice, or null while the organization default applies. */
  timezoneSource: 'organization' | 'crm' | null;
  crmTimezone: string | null;
  crmTimezoneSyncedAt: string | null;
  crmTimezoneSyncError: string | null;
  /** `"hubspot"` when the org's CRM can serve user zones, else null (spec 6.5.2). */
  crmTimezoneProvider: string | null;
  organizationTimezone: string | null;
  organizationTimezoneSourceDefault: string | null;
};

export interface SessionIdentityView {
  /**
   * Derived display name, or null for NO NAME. Never a placeholder: callers
   * render the greeting without a name rather than substituting anything.
   */
  displayName: string | null;
  /** Full session name for shell identity chrome. */
  fullName: string | null;
  /** Initials derived from the same name projection. */
  initials: string | null;
  avatarUrl: string | null;
  /**
   * The organization's own name from the profile payload, or null when the
   * payload carries none.
   *
   * The Home/Results topbar names the organization beside the window
   * ("<Org> · through <as of> · last 30 days"), and this is the only read on
   * those routes that carries it. Null drops the segment rather than
   * substituting a placeholder.
   */
  organizationName: string | null;
  /**
   * The signed-in user's id from the nested `user.id`, as a string, or null
   * when the payload carries none. An opaque key for per-user browser
   * storage; never displayed. Optional so a consumer
   * that builds an identity by hand still type-checks; undefined reads as null.
   */
  userId?: string | null;
  /**
   * The viewer's own timezone facts (spec 6.5.2), or null while the profile
   * read has not answered (pending, failed, or the no-profile degrade) — the
   * state `useDisplayTimeZone` treats as "not loaded" (spec 6.3).
   */
  timezone?: SessionTimeZoneFacts | null;
}

export interface SessionIdentityUser {
  id: number;
  username: string;
  email: string;
  first_name: string;
  last_name: string;
  is_active: boolean;
  date_joined: string;
}

const JIT_SENTINEL_USERNAME = /^user(-\d+)?$/i;

function localPart(value: string): string {
  const [local] = value.split('@', 1);
  return local.trim();
}

function nonEmpty(value: unknown): string | null {
  if (typeof value !== 'string') {
    return null;
  }
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

export function deriveDisplayName(user: Partial<SessionIdentityUser> | undefined): string | null {
  if (!user) {
    return null;
  }

  const firstName = nonEmpty(user.first_name);
  if (firstName) {
    return firstName;
  }

  const lastName = nonEmpty(user.last_name);
  if (lastName) {
    return lastName;
  }

  const username = nonEmpty(user.username);
  if (username) {
    const candidate = username.includes('@') ? localPart(username) : username;
    if (candidate && !JIT_SENTINEL_USERNAME.test(candidate)) {
      return candidate;
    }
  }

  // Step 4 deliberately does NOT apply the sentinel filter. The sentinel guards
  // against a *generated* username; an email local part of "user" is a real
  // address component. This is also why over-matching at step 3 is harmless —
  // a genuine `user@corp.com` identity re-derives the same string here.
  const email = nonEmpty(user.email);
  if (email) {
    const candidate = localPart(email);
    if (candidate) {
      return candidate;
    }
  }

  return null;
}

export function deriveFullName(user: Partial<SessionIdentityUser> | undefined): string | null {
  if (!user) return null;
  const names = [nonEmpty(user.first_name), nonEmpty(user.last_name)].filter(
    (name): name is string => Boolean(name)
  );
  return names.length > 0 ? names.join(' ') : deriveDisplayName(user);
}

export function deriveInitials(name: string | null): string | null {
  if (!name) return null;
  const parts = name.split(/\s+/).filter(Boolean);
  if (parts.length === 0) return null;
  const first = parts[0]?.[0] ?? '';
  const last = parts.length > 1 ? (parts[parts.length - 1]?.[0] ?? '') : '';
  const initials = `${first}${last}`.toUpperCase();
  return initials || null;
}
