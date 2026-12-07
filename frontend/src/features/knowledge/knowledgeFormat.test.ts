import { describe, expect, it } from 'vitest';

import {
  ageLabel,
  basisLabel,
  claimSourceName,
  evidenceOpenLink,
  evidenceSourceLine,
  outcomeAggregate,
  outcomeHealthGroups,
  outcomeOperationLabel,
  outcomeStatusLabel,
  shortDate,
  sourceLabel,
  wikiPageCount,
  zonedHeader,
} from './knowledgeFormat';

describe('knowledge product labels', () => {
  it('renders the epistemic basis in the operator’s words', () => {
    expect(basisLabel('observed')).toBe('Seen in a source');
    expect(basisLabel('asserted')).toBe('Stated in a source');
    expect(basisLabel('inferred')).toBe('Worked out from evidence');
  });

  it('covers every workspace epistemic class so none collapses onto the fallback', () => {
    // The workspace vocabulary emits these two classes as well; without explicit
    // rows they all read "Recorded" and lose the distinction.
    expect(basisLabel('derived')).toBe('Worked out from evidence');
    expect(basisLabel('predicted')).toBe('Forecast from evidence');
  });

  it('never echoes an unknown epistemic class to the user', () => {
    expect(basisLabel('decision_rationale')).toBe('Recorded');
    expect(basisLabel('')).toBe('Recorded');
    expect(basisLabel(null)).toBe('Recorded');
    expect(basisLabel(undefined)).toBe('Recorded');
  });

  it('renders source types in the operator’s words', () => {
    expect(sourceLabel('crm_record_evidence')).toBe('CRM records');
    expect(sourceLabel('integration_outcome_evidence')).toBe('Integration outcomes');
    expect(sourceLabel('interaction_record_evidence')).toBe('Interaction records');
    expect(sourceLabel('research_record_evidence')).toBe('Research records');
    expect(sourceLabel('aria_action_outcome_evidence')).toBe('Aria action outcomes');
    expect(sourceLabel('wiki')).toBe('Wiki pages');
  });

  it('never echoes a raw source_type such as crm or wiki_uat_provider', () => {
    expect(sourceLabel('crm')).toBe('CRM records');
    expect(sourceLabel('wiki_uat_provider')).toBe('Governed source');
    expect(sourceLabel('integration_terminal_outcome')).toBe('Integration outcomes');
    expect(sourceLabel(undefined)).toBe('Governed source');
  });

  it('summarises cited evidence without leaking the wire vocabulary', () => {
    expect(evidenceSourceLine([])).toBe('No cited source is recorded');
    expect(
      evidenceSourceLine([{ source_type: 'integration_outcome_evidence' }] as never)
    ).toBe('1 cited source · Integration outcomes');
    expect(
      evidenceSourceLine([
        { source_type: 'crm_record_evidence' },
        { source_type: 'crm_record_evidence' },
      ] as never)
    ).toBe('2 cited sources · CRM records');
    expect(evidenceSourceLine([{ source_type: 'wiki_uat_provider' }] as never)).toBe(
      '1 cited source · Governed source'
    );
  });

  it('offers only the governed evidence link, never the internal source reference', () => {
    expect(
      evidenceOpenLink({
        open_href: '/research/tables',
        open_label: 'Open Research',
      })
    ).toEqual({ href: '/research/tables', label: 'Open Research' });
  });

  it('names a claim source only when one is cited, else states the absence', () => {
    expect(claimSourceName([{ source_type: 'crm_record_evidence' }] as never)).toBe('CRM records');
    expect(claimSourceName([{ source_type: 'wiki_uat_provider' }] as never)).toBe('Governed source');
    expect(claimSourceName([])).toBe('No cited source is recorded');
    expect(claimSourceName(undefined)).toBe('No cited source is recorded');
  });

  it('keeps a valid governed link even when the source reference is internal', () => {
    expect(
      evidenceOpenLink({
        open_href: '/command-center/integrations',
        open_label: 'Open Integrations',
      })
    ).toEqual({ href: '/command-center/integrations', label: 'Open Integrations' });
  });

  it('shows no link at all rather than exposing an internal or partial reference', () => {
    expect(evidenceOpenLink({ open_href: null, open_label: 'Open Integrations' })).toBeNull();
    expect(evidenceOpenLink({ open_href: '/command-center/integrations', open_label: null })).toBeNull();
    expect(evidenceOpenLink({})).toBeNull();
  });
});

describe('operational outcome aggregate (Ruling 3)', () => {
  it('reads the bounded aggregate from a source row and never invents rows', () => {
    expect(outcomeAggregate({ key: 'integration_outcome_evidence' })).toEqual([]);
    expect(
      outcomeAggregate({ key: 'integration_outcome_evidence', outcome_aggregate: null })
    ).toEqual([]);
    expect(
      outcomeAggregate({
        key: 'integration_outcome_evidence',
        outcome_aggregate: [
          {
            provider: 'hubspot_crm',
            operation: 'sync_contacts',
            status: 'succeeded',
            count: 42,
            first_seen: '2026-10-01T10:00:00Z',
            last_seen: '2026-10-10T10:00:00Z',
          },
        ],
      })
    ).toHaveLength(1);
  });

  it('renders provider, operation and result words, never wire keys', () => {
    expect(outcomeOperationLabel({ provider: 'hubspot_crm', operation: 'sync_contacts' })).toBe(
      'HubSpot · Sync Contacts'
    );
    expect(outcomeOperationLabel({ provider: 'firecrawl_retrieval', operation: 'fetch_company' }))
      .toBe('Firecrawl Retrieval · Fetch Company');
    expect(outcomeStatusLabel('succeeded')).toBe('succeeded');
    expect(outcomeStatusLabel('success')).toBe('succeeded');
    expect(outcomeStatusLabel('dry_run')).toBe('dry run');
  });

  it('groups rows per provider and operation with counts and last success/failure', () => {
    const groups = outcomeHealthGroups([
      {
        key: 'integration_outcome_evidence',
        outcome_aggregate: [
          {
            provider: 'hubspot_crm',
            operation: 'sync_contacts',
            status: 'succeeded',
            count: 42,
            first_seen: '2026-10-01T10:00:00Z',
            last_seen: '2026-10-10T10:00:00Z',
          },
          {
            provider: 'hubspot_crm',
            operation: 'sync_contacts',
            status: 'failed',
            count: 3,
            first_seen: '2026-10-02T09:00:00Z',
            last_seen: '2026-10-11T09:00:00Z',
          },
          {
            provider: 'hubspot_crm',
            operation: 'sync_contacts',
            status: 'blocked',
            count: 1,
            first_seen: '2026-10-03T09:00:00Z',
            last_seen: '2026-10-03T09:00:00Z',
          },
        ],
      },
      {
        key: 'research_outcome_evidence',
        outcome_aggregate: [
          {
            provider: 'research_tables',
            operation: 'stage_key',
            status: 'succeeded',
            count: 7,
            last_seen: '2026-10-09T08:00:00Z',
          },
        ],
      },
    ]);
    expect(groups).toHaveLength(2);
    const hubspot = groups.find(group => group.label === 'HubSpot · Sync Contacts');
    expect(hubspot).toBeDefined();
    expect(hubspot?.results).toEqual(
      expect.arrayContaining([
        { label: 'succeeded', count: 42 },
        { label: 'failed', count: 3 },
        { label: 'blocked', count: 1 },
      ])
    );
    // Last success/failure come only from outcome rows of that family.
    expect(hubspot?.lastSuccess).toBe('2026-10-10T10:00:00Z');
    expect(hubspot?.lastFailure).toBe('2026-10-11T09:00:00Z');
    const research = groups.find(group => group.label === 'Research Tables · Stage Key');
    expect(research?.lastSuccess).toBe('2026-10-09T08:00:00Z');
    expect(research?.lastFailure).toBeNull();
  });

  it('reads the wiki page count from the workspace summary or reports no count', () => {
    expect(wikiPageCount({ accepted_count: 2557, page_count: 128 })).toBe(128);
    expect(wikiPageCount({ accepted_count: 2557 })).toBeNull();
    expect(wikiPageCount({ accepted_count: 2557, page_count: null })).toBeNull();
    expect(wikiPageCount(undefined)).toBeNull();
  });
});

// The display zone in these tests is Los Angeles, not the runner zone (America/New_York): every
// pinned instant falls on a different calendar day in the two zones.
const LA = 'America/Los_Angeles';
const NOW = new Date('2026-06-01T12:00:00Z');

describe('knowledge dates in the display zone', () => {
  it("[acceptance] shortDate shows an instant's display-zone day with the label and a date key as its calendar day", () => {
    // 04:30Z on Mar 10 is Mar 10 in New York and Mar 9 in Los Angeles.
    expect(shortDate('2026-03-10T04:30:00Z', LA, { now: NOW })).toBe('Mar 9 PT');
    expect(shortDate('2026-03-10', LA, { now: NOW })).toBe('Mar 10');
    expect(shortDate('2026-03-10', 'Asia/Tokyo', { now: NOW })).toBe('Mar 10');
  });

  it('shortDate drops the zone label when the caller names the zone elsewhere', () => {
    expect(shortDate('2026-03-10T04:30:00Z', LA, { withZoneName: false, now: NOW })).toBe('Mar 9');
  });

  it('shortDate shows the year only when it differs from the current year', () => {
    expect(shortDate('2025-03-10T04:30:00Z', LA, { now: NOW })).toBe('Mar 9, 2025 PT');
    expect(shortDate('2025-03-10', LA, { now: NOW })).toBe('Mar 10, 2025');
  });

  it('shortDate reads an absent or invalid value as not recorded', () => {
    expect(shortDate(null, LA)).toBe('Not recorded');
    expect(shortDate('', LA)).toBe('Not recorded');
    expect(shortDate('not a date', LA)).toBe('Not recorded');
    expect(shortDate('2026-13-45', LA)).toBe('Not recorded');
  });

  it('[acceptance] ageLabel says Yesterday across a display-zone midnight that is under 24 hours ago', () => {
    // 06:00Z is 11 PM on Mar 9 in Los Angeles; 08:00Z is 1 AM on Mar 10. In New York both are Mar 10.
    const now = new Date('2026-03-10T08:00:00Z');
    expect(ageLabel('2026-03-10T06:00:00Z', LA, { now })).toBe('Yesterday');
  });

  it('ageLabel counts display-zone calendar days, not 24-hour blocks', () => {
    // 11:30 PM Mar 9 to 12:30 AM Mar 11 in Los Angeles: 25 hours, two calendar days.
    const now = new Date('2026-03-11T07:30:00Z');
    expect(ageLabel('2026-03-10T06:30:00Z', LA, { now })).toBe('2 days ago');
    // 12:30 AM to 11:30 PM on Mar 10 in Los Angeles: 23 hours, the same calendar day.
    expect(ageLabel('2026-03-10T07:30:00Z', LA, { now: new Date('2026-03-11T06:30:00Z') })).toBe(
      'Today'
    );
  });

  it('ageLabel reads a future instant as today', () => {
    const now = new Date('2026-03-10T08:00:00Z');
    expect(ageLabel('2026-03-12T08:00:00Z', LA, { now })).toBe('Today');
  });

  it('ageLabel falls back to the date after 30 days, with the label unless the caller drops it', () => {
    const now = new Date('2026-06-01T12:00:00Z');
    expect(ageLabel('2026-03-10T04:30:00Z', LA, { now })).toBe('Mar 9 PT');
    expect(ageLabel('2026-03-10T04:30:00Z', LA, { withZoneName: false, now })).toBe('Mar 9');
  });

  it('ageLabel reads an absent or invalid value as not recorded', () => {
    expect(ageLabel(undefined, LA)).toBe('Not recorded');
    expect(ageLabel('not a date', LA)).toBe('Not recorded');
  });

  it('ageLabel never throws for an unknown zone name', () => {
    const now = new Date('2026-03-10T08:00:00Z');
    expect(() => ageLabel('2026-03-09T08:00:00Z', 'Not/A_Zone', { now })).not.toThrow();
  });
});

describe('zonedHeader', () => {
  it('names the display zone once in a column header', () => {
    expect(zonedHeader('Last success', 'UTC')).toBe('Last success (UTC)');
    expect(zonedHeader('Last seen', LA)).toBe('Last seen (PT)');
  });

  it('names a daylight saving zone without a generic abbreviation by its place name', () => {
    // Europe/London is GMT in January and GMT+1 in July, so the offset name would
    // go stale mid-table; the header needs the name that never changes.
    expect(zonedHeader('Last success', 'Europe/London')).toBe('Last success (London)');
  });

  it('drops the bracket when the zone has no label', () => {
    expect(zonedHeader('Used', 'Not/A_Zone')).toBe('Used');
  });
});
