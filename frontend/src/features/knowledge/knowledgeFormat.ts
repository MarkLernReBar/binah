import { humanizeKnowledgeToken } from '@/data/knowledgeGraphProjection';
import { calendarDayKey, formatInstant, zoneColumnLabel } from '@/lib/time/formatInstant';
import type { KnowledgeClaim, KnowledgeEvidence, KnowledgeSource } from '@/data/organizationKnowledge';

/** Shared label rule for knowledge tokens: snake_case and kebab-case to title case. */
export const humanize = humanizeKnowledgeToken;

const NATIVE_FOLDER_LABELS: Record<string, string> = {
  company: 'Company',
  products: 'Products',
  'customers-and-icp': 'Customers and ICP',
  'messaging-and-voice': 'Messaging and voice',
  'objections-and-competitors': 'Objections and competitors',
  playbooks: 'Playbooks',
  'client-or-workspace': 'By client or workspace',
};

/** Operator-facing folder name: maps canonical native folder slugs and humanizes kebab/snake slugs while preserving already-human folder names. */
export function formatFolderLabel(folder: string): string {
  const trimmed = folder.trim();
  if (!trimmed) return '';
  const canonical = NATIVE_FOLDER_LABELS[trimmed.toLowerCase()];
  if (canonical) return canonical;
  if (/[-_]/.test(trimmed)) return humanize(trimmed);
  return trimmed;
}

/**
 * Product labels for the knowledge taxonomy. The wire vocabulary
 * (`epistemic_class`, `source_type`) is an internal contract; none of its raw
 * values may reach a user, so every caller resolves through these maps and
 * falls back to a plain phrase rather than exposing an identifier.
 */
const SOURCE_LABELS: Record<string, string> = {
  aria_action_outcome_evidence: 'Aria action outcomes',
  crm: 'CRM records',
  crm_record_evidence: 'CRM records',
  data_movement_event: 'Data movement',
  declared_reference: 'Referenced document',
  effect_ledger: 'Recorded effects',
  integration_outcome_evidence: 'Integration outcomes',
  integration_terminal_outcome: 'Integration outcomes',
  interaction_record_evidence: 'Interaction records',
  research_outcome_evidence: 'Research outcomes',
  research_record_evidence: 'Research records',
  wiki: 'Wiki pages',
  wiki_document_evidence: 'Wiki pages',
};

/** Where a claim came from, in the operator's words. */
export function sourceLabel(value: string | null | undefined): string {
  if (!value) return 'Governed source';
  return SOURCE_LABELS[value] ?? 'Governed source';
}

/** "2 cited sources · CRM records", or an explicit absence. */
export function evidenceSourceLine(evidence: KnowledgeEvidence[] | undefined): string {
  const cited = evidence ?? [];
  if (!cited.length) return 'No cited source is recorded';
  return `${cited.length} cited ${cited.length === 1 ? 'source' : 'sources'} · ${sourceLabel(cited[0]!.source_type)}`;
}

/**
 * A claim's source in the operator's words — or the explicit absence. A claim
 * with no cited evidence never reads as though a governed source exists.
 */
export function claimSourceName(evidence: KnowledgeEvidence[] | undefined): string {
  const cited = evidence ?? [];
  return cited.length ? sourceLabel(cited[0]!.source_type) : 'No cited source is recorded';
}

/**
 * The one link an operator may follow from an evidence row. `source_ref` is an
 * internal pointer (`integration-event:<uuid>:failed`) and is never shown; the
 * governed `open_href`/`open_label` pair is the only user-facing way out.
 */
export function evidenceOpenLink(evidence: {
  open_href?: string | null;
  open_label?: string | null;
}): { href: string; label: string } | null {
  if (evidence.open_href && evidence.open_label) {
    return { href: evidence.open_href, label: evidence.open_label };
  }
  return null;
}

export type KnowledgeDateOptions = {
  /** Append the display zone's short name to an instant. Default true; a table cell whose header names the zone passes false. */
  withZoneName?: boolean;
  /** Clock for the year rule and the day count; defaults to the current time. */
  now?: number | Date;
};

const DATE_KEY = /^\d{4}-\d{2}-\d{2}$/;

/**
 * `Mar 9 PT`: the calendar day of an instant in the display zone, with the zone's short name
 * unless `withZoneName` is false. A `YYYY-MM-DD` key is already a calendar day, so it reads as
 * that day with no zone name. 'Not recorded' for an absent or invalid value.
 */
export function shortDate(
  value: string | null | undefined,
  timeZone: string | undefined,
  options: KnowledgeDateOptions = {}
): string {
  if (!value) return 'Not recorded';
  const formatted = DATE_KEY.test(value)
    ? formatInstant(`${value}T00:00:00Z`, 'UTC', {
        withTime: false,
        withZoneName: false,
        now: options.now,
      })
    : formatInstant(value, timeZone, {
        withTime: false,
        withZoneName: options.withZoneName ?? true,
        now: options.now,
      });
  return formatted || 'Not recorded';
}

/**
 * A subject/source reference reads as a short name (the leaf portion), never as
 * a raw `entity:account:acct-1`-class key or a UUID.
 */
export function subjectLabel(subjectRef: string | null | undefined): string {
  const raw = String(subjectRef ?? '').trim();
  if (!raw) return 'Recorded item';
  const leaf = raw.split(':').pop() ?? raw;
  const name = humanize(leaf.replaceAll('-', ' ')).trim();
  return name || 'Recorded item';
}

const BASIS_LABELS: Record<string, string> = {
  observed: 'Seen in a source',
  asserted: 'Stated in a source',
  inferred: 'Worked out from evidence',
  // The workspace vocabulary also emits these two classes; without them they
  // would all collapse onto the "Recorded" fallback and lose the distinction.
  derived: 'Worked out from evidence',
  predicted: 'Forecast from evidence',
};

/** Epistemic basis in plain language — never the raw class name. */
export function basisLabel(value: string | null | undefined): string {
  const key = String(value ?? '').trim().toLowerCase();
  return BASIS_LABELS[key] ?? 'Recorded';
}

/**
 * A table column header that names the display zone once (decision D8): 'Last success (ET)'
 * above cells that carry no zone name. The bare label when the zone has no short name.
 */
export function zonedHeader(label: string, timeZone: string | undefined): string {
  const zone = zoneColumnLabel(timeZone);
  return zone ? `${label} (${zone})` : label;
}

/** A 'YYYY-MM-DD' key as a whole number of days since 1970-01-01. */
function dayNumber(key: string): number {
  const [year, month, day] = key.split('-').map(Number);
  return Date.UTC(year!, month! - 1, day!) / 86_400_000;
}

/** Calendar days from `at` to `now` in `timeZone`; a date key `value` is its own day. Throws for an unknown zone. */
function calendarDaysBetween(value: string, at: Date, now: Date, timeZone: string | undefined) {
  const atKey = DATE_KEY.test(value) ? value : calendarDayKey(at, timeZone);
  return dayNumber(calendarDayKey(now, timeZone)) - dayNumber(atKey);
}

/**
 * 'Today', 'Yesterday' or 'N days ago', counted in display-zone calendar days (decision D4), not
 * 24-hour blocks. The words carry no zone name. After 30 days it is the date, as `shortDate`
 * formats it with the same `withZoneName`. A future instant reads as today.
 */
export function ageLabel(
  value: string | null | undefined,
  timeZone: string | undefined,
  options: KnowledgeDateOptions = {}
): string {
  if (!value) return 'Not recorded';
  const at = new Date(value);
  if (Number.isNaN(at.getTime())) return 'Not recorded';
  const now = options.now === undefined ? new Date() : new Date(options.now);
  let distance: number;
  try {
    distance = calendarDaysBetween(value, at, now, timeZone);
  } catch {
    // An unknown zone name: count the days in the viewer's own zone.
    distance = calendarDaysBetween(value, at, now, undefined);
  }
  const days = Math.max(0, distance);
  if (days === 0) return 'Today';
  if (days === 1) return 'Yesterday';
  if (days < 30) return `${days} days ago`;
  return shortDate(value, timeZone, options);
}

export function locatorLabel(locator: Record<string, unknown> | undefined): string {
  if (!locator) return '';
  return Object.entries(locator)
    .filter(([, value]) => typeof value === 'string' || typeof value === 'number')
    .map(([key, value]) => `${humanize(key)} · ${String(value)}`)
    .join(' · ');
}

export function quotedInteraction(claim: KnowledgeClaim | undefined) {
  const evidence = claim?.payload?.evidence;
  if (!evidence || typeof evidence !== 'object' || Array.isArray(evidence)) return null;
  const quote = 'quote' in evidence ? String(evidence.quote || '').trim() : '';
  if (!quote) return null;
  return {
    quote,
    speaker: 'speaker' in evidence ? String(evidence.speaker || '').trim() : '',
  };
}

/**
 * The bounded Ruling-3 operational-outcome aggregate that rides on a source
 * row (`outcome_aggregate`): per (provider, operation, status) run counts with
 * first/last seen. Machine runs are evidence, not knowledge, so the workspace
 * never lists them per event — this aggregate is the only knowledge-side view.
 * The wire field is additive and `@/data/organizationKnowledge` has not
 * declared it yet, so these helpers are its single typed access point;
 * everything below stays structural, never `any`.
 */
export type KnowledgeOutcomeAggregateRow = {
  provider: string;
  operation: string;
  status: string;
  count: number;
  first_seen?: string | null;
  last_seen?: string | null;
};

export type KnowledgeSourceOutcomes = Pick<KnowledgeSource, 'key'> & {
  outcome_aggregate?: KnowledgeOutcomeAggregateRow[] | null;
};

const OUTCOME_STATUS_WORDS: Record<string, string> = {
  success: 'succeeded',
  succeeded: 'succeeded',
  failure: 'failed',
  failed: 'failed',
  error: 'failed',
  errored: 'failed',
  cancelled: 'canceled',
  dry_run: 'dry run',
};

/** Run result in plain words — never the raw status token. */
export function outcomeStatusLabel(value: string | null | undefined): string {
  const token = String(value ?? '').trim().toLowerCase();
  if (!token) return 'unknown';
  return OUTCOME_STATUS_WORDS[token] ?? humanize(token).toLowerCase();
}

const OUTCOME_PROVIDER_LABELS: Record<string, string> = {
  hubspot: 'HubSpot',
  hubspot_crm: 'HubSpot',
  mailgun: 'Mailgun',
  mailgun_sender: 'Mailgun',
  salesforce: 'Salesforce',
  salesforce_crm: 'Salesforce',
};

/** The connected system in the operator's words — never a provider key. */
export function outcomeProviderLabel(value: string | null | undefined): string {
  const token = String(value ?? '').trim();
  if (!token) return 'Connected system';
  return OUTCOME_PROVIDER_LABELS[token.toLowerCase()] ?? humanize(token);
}

/** `HubSpot · Sync Contacts` — provider and operation, never wire keys. */
export function outcomeOperationLabel(
  row: Pick<KnowledgeOutcomeAggregateRow, 'provider' | 'operation'>
): string {
  const operation = String(row.operation ?? '').trim();
  return `${outcomeProviderLabel(row.provider)} · ${operation ? humanize(operation) : 'Run'}`;
}

/** The aggregate rows a source carries; absent or malformed reads as none. */
export function outcomeAggregate(
  source: KnowledgeSourceOutcomes | null | undefined
): KnowledgeOutcomeAggregateRow[] {
  const rows = source?.outcome_aggregate;
  return Array.isArray(rows) ? rows : [];
}

/** Whether the payload carries this aggregate at all (vs a week with no runs). */
export function declaresOutcomeAggregate(source: KnowledgeSourceOutcomes): boolean {
  return Array.isArray(source.outcome_aggregate);
}

export type OutcomeHealthGroup = {
  key: string;
  label: string;
  results: Array<{ label: string; count: number }>;
  lastSuccess: string | null;
  lastFailure: string | null;
};

/**
 * One row per provider/operation: per-result counts plus the last run that
 * succeeded and the last that failed. Only a success-family result reports a
 * last success and only a failure-family result reports a last failure — a
 * blocked or dry-run row is counted but never claims either.
 */
export function outcomeHealthGroups(
  sources: ReadonlyArray<KnowledgeSourceOutcomes>
): OutcomeHealthGroup[] {
  type Mutable = {
    key: string;
    label: string;
    results: Map<string, { label: string; count: number }>;
    lastSuccess: string | null;
    lastFailure: string | null;
  };
  const groups = new Map<string, Mutable>();
  for (const source of sources) {
    for (const row of outcomeAggregate(source)) {
      const key = `${row.provider}\u0000${row.operation}`;
      const group = groups.get(key) ?? {
        key,
        label: outcomeOperationLabel(row),
        results: new Map(),
        lastSuccess: null,
        lastFailure: null,
      };
      const label = outcomeStatusLabel(row.status);
      const result = group.results.get(label) ?? { label, count: 0 };
      result.count += Number(row.count) || 0;
      group.results.set(label, result);
      const seen = typeof row.last_seen === 'string' ? row.last_seen : null;
      if (seen && label === 'succeeded' && (!group.lastSuccess || seen > group.lastSuccess)) {
        group.lastSuccess = seen;
      }
      if (seen && label === 'failed' && (!group.lastFailure || seen > group.lastFailure)) {
        group.lastFailure = seen;
      }
      groups.set(key, group);
    }
  }
  return [...groups.values()]
    .map(group => ({
      key: group.key,
      label: group.label,
      results: [...group.results.values()],
      lastSuccess: group.lastSuccess,
      lastFailure: group.lastFailure,
    }))
    .sort(
      (left, right) =>
        right.results.reduce((total, result) => total + result.count, 0) -
          left.results.reduce((total, result) => total + result.count, 0) ||
        left.label.localeCompare(right.label)
    );
}

/**
 * Governed wiki-page count from the workspace summary (`page_count`) — the
 * unit the wiki index lists, never the accepted-claim count relabelled. The
 * field is additive and the data layer has not declared it yet; a payload that
 * predates it reads as no count, so the UI omits the number instead of
 * substituting claims for pages.
 */
export function wikiPageCount(
  summary: { accepted_count: number; page_count?: number | null } | null | undefined
): number | null {
  const raw = summary?.page_count;
  return typeof raw === 'number' && Number.isFinite(raw) ? raw : null;
}
