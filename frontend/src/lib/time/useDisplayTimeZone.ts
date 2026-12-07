/**
 * The viewer's display zone (tz-policy spec 6.3) — DISPLAY ONLY.
 *
 * No scheduling code, backend or frontend, reads `date_display_zone`
 * (spec 8.5): changing it changes how a date looks, never when anything
 * happens. The rules, in order:
 *
 * | effective preference | Display zone                                |
 * |----------------------|---------------------------------------------|
 * | `working`            | the effective working zone from the profile |
 * | `device`             | `Intl.DateTimeFormat().resolvedOptions()`  |
 * | profile not loaded   | the page payload zone if present, else      |
 * |                      | undefined (the browser zone)                |
 *
 * The effective preference is the server's `effective_date_display_zone`:
 * the viewer's own choice, else the organization default. A payload without
 * it falls back to the own choice, then the organization default, and only
 * when nothing is known to `working`.
 *
 * The effective working zone itself is resolver-owned on the backend (spec
 * 6.5.2) and arrives through the session identity facts; this module never
 * re-derives it (spec 8.1, one computation).
 */
import { useSessionIdentity } from '@/data/useSessionIdentity';
import { canonicalTimeZone } from '@/lib/time/canonicalTimeZone';

export type DisplayZonePreference = 'working' | 'device';

/**
 * The device's own zone by its current IANA name (`Asia/Kolkata`, not the
 * runtime's legacy `Asia/Calcutta`), or undefined when the runtime refuses to
 * name one. The `try` is real: `resolvedOptions()` throws on some embedded
 * runtimes.
 */
export function deviceTimeZone(): string | undefined {
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return zone ? canonicalTimeZone(zone) : undefined;
  } catch {
    return undefined;
  }
}

export type ResolveDisplayZoneInput = {
  /** The effective preference (`effective_date_display_zone`), when the server sent one. */
  preference?: DisplayZonePreference | null;
  /** The viewer's own choice; the first fallback when `preference` is absent. */
  ownPreference?: DisplayZonePreference | null;
  /** The organization default; the second fallback when `preference` is absent. */
  organizationDefault?: DisplayZonePreference | null;
  /** The resolver-owned working zone (spec 6.5.2). */
  effectiveWorkingTimezone?: string | null;
  /** False while the profile read has not answered with facts. */
  profileLoaded: boolean;
  /** The page payload's organization zone, used only while unloaded. */
  fallbackZone?: string | null;
};

/**
 * The spec 6.3 rule as one pure function. `undefined` means "the viewer's own
 * zone": every caller that formats an instant must treat `undefined` as the
 * runtime default, never as an error and never as a guessed named zone.
 */
export function resolveDisplayZone(input: ResolveDisplayZoneInput): string | undefined {
  const preference =
    input.preference ?? input.ownPreference ?? input.organizationDefault ?? 'working';
  if (preference === 'device') {
    return deviceTimeZone();
  }
  const working = input.profileLoaded ? input.effectiveWorkingTimezone?.trim() || null : null;
  if (working) return working;
  return input.fallbackZone?.trim() || undefined;
}

/**
 * The viewer's display zone for this page render. `fallbackZone` is the
 * page payload's own organization zone (the approvals envelope's
 * `organization_timezone`, spec 6.3's not-loaded row); pass nothing when the
 * page carries no such key, and the runtime default applies.
 */
export function useDisplayTimeZone(fallbackZone?: string | null): string | undefined {
  const { data } = useSessionIdentity();
  const facts = data?.timezone ?? null;
  return resolveDisplayZone({
    preference: facts?.dateDisplayZone ?? null,
    ownPreference: facts?.ownDateDisplayZone ?? null,
    organizationDefault: facts?.organizationDateDisplayZoneDefault ?? null,
    effectiveWorkingTimezone: facts?.effectiveWorkingTimezone ?? null,
    profileLoaded: facts !== null,
    fallbackZone,
  });
}
