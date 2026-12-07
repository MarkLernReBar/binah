/**
 * The display zone this standalone screen formats instants in.
 *
 * The host's preference-aware zone resolver
 * (``@/lib/time/useDisplayTimeZone``) reads the session-identity query, i.e. it
 * belongs to the app shell. This module is deliberately independent of it: the
 * trainer screen must render with no host provider mounted, so it formats in the
 * device's own IANA zone.
 *
 * The distinction is display-only in both cases — nothing schedules off it — and
 * it is stated here rather than hidden because a host integration will want to
 * REPLACE this hook with the preference-aware one, not add a second formatter.
 */

import { canonicalTimeZone } from '@/lib/time/canonicalTimeZone';

export function deviceDisplayTimeZone(): string | undefined {
  try {
    const zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    return zone ? canonicalTimeZone(zone) : undefined;
  } catch {
    // Some embedded runtimes throw from resolvedOptions(); an undefined zone
    // means "browser default" to Intl, which is the right degradation.
    return undefined;
  }
}

export function useDisplayTimeZone(): string | undefined {
  return deviceDisplayTimeZone();
}
