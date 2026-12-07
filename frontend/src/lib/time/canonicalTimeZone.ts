/**
 * Current IANA names for the legacy zone IDs the runtime still returns.
 *
 * V8's `Intl.supportedValuesOf('timeZone')` and
 * `Intl.DateTimeFormat().resolvedOptions().timeZone` answer CLDR canonical IDs,
 * so a user in India sees `Asia/Calcutta`, not `Asia/Kolkata`. Both names are
 * aliases of one zone: times are already correct, only the name changes.
 *
 * The table holds ONLY renames of the same place. It does not hold merged
 * backward links (distinct places with identical rules since 1970, such as
 * `Europe/Stockholm` -> `Europe/Berlin`): mapping those would replace the
 * user's city with another country's. UTC, GMT and `Etc/*` are not in it.
 * `backend/users/timezone_ids.py` holds the same pairs, and both test suites
 * pin the identical list.
 *
 * A leaf module: it imports nothing from the other time modules.
 */
export const LEGACY_TIME_ZONE_RENAMES: Readonly<Record<string, string>> = Object.freeze({
  'Africa/Asmera': 'Africa/Asmara',
  'America/Buenos_Aires': 'America/Argentina/Buenos_Aires',
  'America/Catamarca': 'America/Argentina/Catamarca',
  'America/Coral_Harbour': 'America/Atikokan',
  'America/Cordoba': 'America/Argentina/Cordoba',
  'America/Godthab': 'America/Nuuk',
  'America/Indianapolis': 'America/Indiana/Indianapolis',
  'America/Jujuy': 'America/Argentina/Jujuy',
  'America/Louisville': 'America/Kentucky/Louisville',
  'America/Mendoza': 'America/Argentina/Mendoza',
  'Asia/Calcutta': 'Asia/Kolkata',
  'Asia/Katmandu': 'Asia/Kathmandu',
  'Asia/Rangoon': 'Asia/Yangon',
  'Asia/Saigon': 'Asia/Ho_Chi_Minh',
  'Atlantic/Faeroe': 'Atlantic/Faroe',
  'Europe/Kiev': 'Europe/Kyiv',
  'Pacific/Enderbury': 'Pacific/Kanton',
  'Pacific/Ponape': 'Pacific/Pohnpei',
  'Pacific/Truk': 'Pacific/Chuuk',
});

const LEGACY_BY_CURRENT: ReadonlyMap<string, readonly string[]> = (() => {
  const byCurrent = new Map<string, string[]>();
  for (const [legacy, current] of Object.entries(LEGACY_TIME_ZONE_RENAMES)) {
    byCurrent.set(current, [...(byCurrent.get(current) ?? []), legacy]);
  }
  return byCurrent;
})();

/** The current IANA name for `id`, or `id` unchanged when it is not a legacy rename. */
export function canonicalTimeZone(id: string): string {
  return Object.prototype.hasOwnProperty.call(LEGACY_TIME_ZONE_RENAMES, id)
    ? LEGACY_TIME_ZONE_RENAMES[id]!
    : id;
}

/** The legacy IDs that rename to `current` (for search), or an empty list. */
export function legacyTimeZoneAliases(current: string): readonly string[] {
  return LEGACY_BY_CURRENT.get(current) ?? [];
}
