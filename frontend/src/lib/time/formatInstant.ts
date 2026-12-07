/**
 * The one shared home for display-zone time formatting (tz-policy spec 6.4.1).
 *
 * `zoneLabel`, `withZone` and `formatClock` moved here from
 * `features/lanes/workspace/laneWorkspaceModel.ts` unchanged — the lanes clocks
 * and the approval-card calendar item are the same problem, one instant
 * labelled in one named zone, so there is one copy, not two (spec 8.1).
 * `formatInstant` is the spec 6.4.1 `<when>` the approval card renders.
 *
 * en-US 12-hour everywhere (spec Q4), matching the approvals detail page's
 * `formatApprovalDue`. The unit test project pins TZ=America/New_York
 * (frontend/vitest.config.ts) so date tests are host-independent; every
 * assertion here still names its zone explicitly.
 */
import { canonicalTimeZone } from '@/lib/time/canonicalTimeZone';

function dayKey(date: Date, timeZone?: string): string {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(date);
}

/**
 * The calendar day after a 'YYYY-MM-DD' key. Calendar arithmetic, not "now plus 24 hours": a day
 * with a daylight saving change has 23 or 25 hours.
 */
function nextDayKey(key: string): string {
  const [year, month, day] = key.split('-').map(Number);
  return new Date(Date.UTC(year!, month! - 1, day! + 1)).toISOString().slice(0, 10);
}

/** The calendar day of `at` in `timeZone` as 'YYYY-MM-DD'. Throws for an unknown zone, like Intl. */
export function calendarDayKey(at: Date, timeZone?: string): string {
  return dayKey(at, timeZone);
}

/**
 * A 'YYYY-MM-DD' calendar-day key rendered as `<Weekday>, <Mon> <D>` — `Monday, Nov 3`.
 *
 * A key is already a calendar day, not an instant, so there is no zone to convert and no day to
 * shift: the parts are read in UTC so the label names the key's own day on every host. `''` for a
 * missing or malformed key, so the caller can fall back to the raw text. A shape-valid key that is
 * not a real day — `2026-02-31` — is malformed too: `Date.UTC` rolls it into March, and the label
 * would then name a day the key never held, so the parts are compared back before formatting.
 */
export function calendarDayLabel(key: string | null | undefined): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(typeof key === 'string' ? key.trim() : '');
  if (!match) return '';
  const month = Number(match[2]) - 1;
  const day = Number(match[3]);
  const at = new Date(Date.UTC(Number(match[1]), month, day));
  if (Number.isNaN(at.getTime())) return '';
  if (at.getUTCMonth() !== month || at.getUTCDate() !== day) return '';
  return new Intl.DateTimeFormat('en-US', {
    timeZone: 'UTC',
    weekday: 'long',
    month: 'short',
    day: 'numeric',
  }).format(at);
}

function zoneNameOf(
  timeZone: string | undefined,
  at: Date,
  style: 'shortGeneric' | 'short' | 'longGeneric' | 'long'
) {
  return (
    new Intl.DateTimeFormat('en-US', { timeZone, timeZoneName: style })
      .formatToParts(at)
      .find(part => part.type === 'timeZoneName')?.value ?? ''
  );
}

/**
 * The zone's short name at `at`: the generic abbreviation when it is one ("MT", "ET"), else the
 * specific one ("UTC", "GMT+1"). '' for a zone name the runtime does not know.
 */
export function zoneLabel(timeZone?: string, at: Date = new Date()): string {
  try {
    const generic = zoneNameOf(timeZone, at, 'shortGeneric');
    if (/^[A-Z]{1,5}$/.test(generic)) return generic;
    return zoneNameOf(timeZone, at, 'short');
  } catch {
    return '';
  }
}

/**
 * The zone name for a table column header that sits above many rows (display-zone rule D8).
 * A header has no single instant, so the name must not change with daylight saving time: the
 * generic abbreviation when there is one ("ET", "PT", "MST"); else the short name when it is the
 * same in January and July ("UTC", "GMT+9", "GMT+5:30"); else the zone's place name ("London",
 * "Berlin", "Sydney"). With no zone it names the runtime zone. A legacy ID names its current
 * place ("Europe/Kiev" -> "Kyiv"), for a passed-in zone and the runtime zone alike. '' for a
 * zone name the runtime does not know.
 */
export function zoneColumnLabel(timeZone?: string): string {
  try {
    const zone = canonicalTimeZone(
      timeZone && timeZone.trim()
        ? timeZone.trim()
        : new Intl.DateTimeFormat().resolvedOptions().timeZone
    );
    const now = new Date();
    const generic = zoneNameOf(zone, now, 'shortGeneric');
    if (/^[A-Z]{1,5}$/.test(generic)) return generic;
    const year = now.getUTCFullYear();
    const winter = zoneNameOf(zone, new Date(Date.UTC(year, 0, 15, 12)), 'short');
    const summer = zoneNameOf(zone, new Date(Date.UTC(year, 6, 15, 12)), 'short');
    if (winter === summer) return winter;
    return zonePlaceName(zone);
  } catch {
    return '';
  }
}

/**
 * The zone's long name at `at`: the generic one ("Eastern Time", "India Standard Time"), else the
 * long specific one when the generic name is only an offset ("Coordinated Universal Time"). ''
 * for an empty or unknown zone name, never a thrown error.
 */
export function zoneLongName(timeZone?: string | null, at: Date = new Date()): string {
  const zone = typeof timeZone === 'string' ? timeZone.trim() : '';
  if (!zone) return '';
  try {
    const generic = zoneNameOf(zone, at, 'longGeneric');
    if (generic && !/^GMT([+-]|$)/.test(generic)) return generic;
    return zoneNameOf(zone, at, 'long') || generic;
  } catch {
    return '';
  }
}

/** The zone's UTC offset in milliseconds at the instant `ms`. Throws for an unknown zone. */
function zoneOffsetMs(ms: number, timeZone: string): number {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone,
    hourCycle: 'h23',
    year: 'numeric',
    month: 'numeric',
    day: 'numeric',
    hour: 'numeric',
    minute: 'numeric',
    second: 'numeric',
  }).formatToParts(new Date(ms));
  const part = (type: Intl.DateTimeFormatPartTypes) =>
    Number(parts.find(item => item.type === type)?.value ?? 0);
  const wallAsUtc = Date.UTC(
    part('year'),
    part('month') - 1,
    part('day'),
    part('hour'),
    part('minute'),
    part('second')
  );
  return wallAsUtc - Math.floor(ms / 1000) * 1000;
}

/**
 * The instant at which the wall clock in `timeZone` reads `time`, on the calendar day that `on`
 * falls on in that zone — e.g. 9:00 in America/Chicago on the day of 2026-11-02T12:00Z is
 * 2026-11-02T15:00Z. The offset is the one in force at that wall time, so DST days answer
 * correctly. A wall time that a spring-forward skips lands one offset step later. null for an
 * empty or unknown zone name, never a thrown error.
 */
export function instantAtWallClock(
  timeZone: string | null | undefined,
  time: { hour: number; minute: number },
  on: Date = new Date()
): Date | null {
  const zone = typeof timeZone === 'string' ? timeZone.trim() : '';
  if (!zone) return null;
  try {
    const [year, month, day] = dayKey(on, zone).split('-').map(Number);
    const wallAsUtc = Date.UTC(year, month - 1, day, time.hour, time.minute);
    const firstGuess = wallAsUtc - zoneOffsetMs(wallAsUtc, zone);
    const settled = wallAsUtc - zoneOffsetMs(firstGuess, zone);
    return new Date(settled);
  } catch {
    return null;
  }
}

/**
 * A backend 'HH:MM' already in the contract's local time, with the zone's short name. With no
 * known contract zone it stays bare: the viewer's own zone would name the wrong clock.
 */
export function withZone(clock: string, timeZone?: string, now: Date = new Date()): string {
  const zone = timeZone ? zoneLabel(timeZone, now) : '';
  return zone ? `${clock} ${zone}` : clock;
}

/**
 * 'HH:MM' today, 'HH:MM tomorrow', 'Mon D HH:MM' further out, '—' when unknown. With
 * `zone`, the zone's short name follows the clock ('17:02 MT', '09:00 UTC tomorrow').
 */
export function formatClock(
  iso: string | null | undefined,
  timeZone?: string,
  now: Date = new Date(),
  options: { zone?: boolean } = {}
): string {
  if (!iso) return '—';
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '—';
  let clock: string;
  let atDay: string;
  let today: string;
  let tomorrow: string;
  try {
    clock = new Intl.DateTimeFormat('en-GB', {
      timeZone,
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(at);
    atDay = dayKey(at, timeZone);
    today = dayKey(now, timeZone);
    tomorrow = nextDayKey(today);
  } catch {
    // an unknown time zone name: fall back to the viewer's own clock
    return formatClock(iso, undefined, now, options);
  }
  if (options.zone) {
    const zone = zoneLabel(timeZone, at);
    if (zone) clock = `${clock} ${zone}`;
  }
  if (atDay === today) return clock;
  if (atDay === tomorrow) return `${clock} tomorrow`;
  const date = new Intl.DateTimeFormat('en-US', {
    timeZone,
    month: 'short',
    day: 'numeric',
  }).format(at);
  return `${date} ${clock}`;
}

/**
 * The zone's place name for tooltip clauses (spec 6.4.2): the last IANA path
 * segment, underscores as spaces — "America/Chicago" → "Chicago",
 * "America/Argentina/Buenos_Aires" → "Buenos Aires", "UTC" → "UTC". '' for an
 * unknown shape, never a thrown error.
 */
export function zonePlaceName(timeZone?: string | null): string {
  const zone = typeof timeZone === 'string' ? timeZone.trim() : '';
  if (!zone) return '';
  const last = zone.split('/').pop() ?? '';
  return last.replace(/_/g, ' ');
}

export type FormatInstantOptions = {
  /** Include `<Mon D>`. Default true; false renders the time alone. */
  withDate?: boolean;
  /** Include `<h:mm AM/PM>`. Default true. */
  withTime?: boolean;
  /** Append the zone's short name (`ET`, fallback `GMT+5:30`). Default true. */
  withZoneName?: boolean;
  /**
   * Year handling: `true` always shows it, `false` never, `undefined` (the
   * default) shows it only when the display-zone year differs from the
   * current one there (spec 6.4.1).
   */
  withYear?: boolean;
  /** Clock for the year rule; defaults to the current time. */
  now?: number | Date;
};

/**
 * `<Mon D>, <h:mm AM/PM> <zone>` in the display zone — spec 6.4.1's `<when>`.
 *
 * `Oct 31, 9:00 AM ET`. The calendar day belongs to the display zone, not UTC
 * (the staging case: 2026-10-27T02:00:00Z is Oct 26 in New York). The year
 * appears only when it differs from the current year in that same zone. `''`
 * for no or malformed input — never a thrown error or an invented date.
 */
export function formatInstant(
  iso: string | null | undefined,
  timeZone?: string,
  options: FormatInstantOptions = {}
): string {
  if (!iso) return '';
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return '';
  const withTime = options.withTime ?? true;
  const withDate = options.withDate ?? true;
  const withZoneName = options.withZoneName ?? true;
  const withYear = options.withYear ?? 'auto';
  const now = options.now === undefined ? new Date() : new Date(options.now);

  let date = '';
  let time = '';
  try {
    if (withDate) {
      const yearInZone = (instant: Date) =>
        Number(new Intl.DateTimeFormat('en-US', { timeZone, year: 'numeric' }).format(instant));
      const yearOfAt = yearInZone(at);
      const yearOfNow = yearInZone(now);
      const showYear = withYear === true || (withYear !== false && yearOfAt !== yearOfNow);
      date = new Intl.DateTimeFormat('en-US', {
        timeZone,
        month: 'short',
        day: 'numeric',
        ...(showYear ? { year: 'numeric' } : {}),
      }).format(at);
    }
    if (withTime) {
      time = new Intl.DateTimeFormat('en-US', {
        timeZone,
        hour: 'numeric',
        minute: '2-digit',
        hour12: true,
      }).format(at);
    }
  } catch {
    // An unknown zone name makes Intl throw only on some runtimes; degrade to
    // the bare en-US form rather than fail the row. The zone label answers ''
    // through zoneLabel's own catch.
    return formatInstant(iso, undefined, { ...options, now: options.now });
  }
  const zone = withZoneName ? zoneLabel(timeZone, at) : '';
  return `${date}${time ? `${date ? ', ' : ''}${time}` : ''}${zone ? ` ${zone}` : ''}`;
}
