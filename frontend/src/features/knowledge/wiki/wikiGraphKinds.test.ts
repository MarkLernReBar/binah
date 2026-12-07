/**
 * One class, one group.
 *
 * The backend collapses the legacy `company` label to `account` at the catalog read
 * (`backend/organization_knowledge/object_types.py`, `WIRE_ALIASES`), but the wire type
 * stays a `BusinessType` that still admits `company` — so every render path that turns a
 * wire type into a group must resolve the alias, not compare it. The failure this guards
 * is a second "Companies" group beside "Accounts" for rows written before the ruling,
 * which splits one class across two toggles and two colors.
 *
 * `businessKind` is that one resolver, and `GROUP_LABELS` is the declared group set. A
 * key added to `GROUP_LABELS` for an alias would reopen the split just as surely as a
 * model that skipped the resolver, so both are asserted.
 */
import { describe, expect, it } from 'vitest';

import { businessTypeSchema } from './wikiCatalogContracts';
import { BRAIN_PAGE_TYPES, typedEntry } from './companyBrainReaderFixtures';
import {
  BEHAVIOUR_LABELS,
  BRAIN_GROUP_KINDS,
  businessKind,
  entryGroup,
  GROUP_LABELS,
  legendGroupsForDrawn,
  previewGraphModel,
  roleGroup,
} from './WikiGraph';
import { graphPreviewSchema } from './wikiGraphPreviewContracts';

describe('one class, one group', () => {
  it('resolves the legacy company label exactly like account, never as its own group', () => {
    expect(Object.keys(GROUP_LABELS)).not.toContain('company');
    expect(Object.keys(GROUP_LABELS)).not.toContain('account');
    for (const roles of [undefined, [], ['competitor'], ['self', 'customer'], ['unknown']]) {
      expect(businessKind('company', roles)).toBe(businessKind('account', roles));
    }
    expect(businessKind('company')).toBe('role_none');
  });

  it('declares a group for every non-organization kind plus the role groups and the six filing groups, and nothing else', () => {
    const core = businessTypeSchema.options.filter(
      kind => kind !== 'company' && kind !== 'account'
    );
    const roleGroups = [
      'role_self',
      'role_competitor',
      'role_customer',
      'role_prospect',
      'role_partner',
      'role_other',
      'role_none',
    ];
    expect([...Object.keys(GROUP_LABELS)].sort()).toEqual(
      [...core, ...roleGroups, ...BRAIN_GROUP_KINDS].sort()
    );
    expect(GROUP_LABELS.role_self).toBe('Self');
    expect(GROUP_LABELS.role_competitor).toBe('Competitors');
    expect(GROUP_LABELS.role_none).toBe('Organizations');
    expect(Object.values(GROUP_LABELS)).not.toContain('Accounts');
  });

  it('opens with the six filing groups in Mark’s fixed order, then today’s groups', () => {
    // The tree and the legend both read this order; `docs/brain-wiki-vocabulary.md` states it
    // and names the words, so a rename or a reorder must change both files together.
    expect(Object.keys(GROUP_LABELS).slice(0, 6)).toEqual([...BRAIN_GROUP_KINDS]);
    expect(BRAIN_GROUP_KINDS.map(kind => GROUP_LABELS[kind])).toEqual([
      'Company',
      'Market',
      'Story',
      'Motion',
      'Memory',
      'Support',
    ]);
    expect(BEHAVIOUR_LABELS).toEqual({ evergreen: 'Evergreen', learned: 'Learned', log: 'Log' });
  });

  it('groups a typed page by its filing group, whatever its BusinessType or roles', () => {
    for (const type of BRAIN_PAGE_TYPES) {
      const entry = typedEntry(type, { businessType: 'segment' });
      expect(entryGroup(entry)).toBe(`brain_${type.group}`);
      // A role never outranks the page type: a typed person is not a competitor group.
      const withRole = {
        ...entry,
        classification: {
          ...entry.classification,
          type: 'account' as const,
          roles: [
            { role: 'competitor', status: 'accepted' as const, valid_from: null, valid_to: null },
          ],
        },
      };
      expect(entryGroup(withRole)).toBe(`brain_${type.group}`);
    }
  });

  it('keeps an untyped page’s group exactly as before', () => {
    const page = typedEntry(BRAIN_PAGE_TYPES[1]);
    const withoutType = {
      ...page,
      classification: { ...page.classification, brain_type: undefined },
    };
    expect(entryGroup(withoutType)).toBe('unclassified');
  });

  it('paints a preview node in its filing group when the wire sends one', () => {
    const preview = graphPreviewSchema.parse({
      scope: 'accepted',
      nodes: [
        { id: 'brain:icp', kind: 'icp', label: 'ICP', group: 'market' },
        { id: 'article:pricing', kind: 'concept', label: 'Pricing' },
      ],
      edges: [],
      caps: { nodes: 3, edges: 0 },
      coverage: {
        node_count: 2,
        edge_count: 0,
        node_total: 2,
        edge_total: 0,
        truncated: false,
      },
    });
    expect(previewGraphModel(preview)?.nodes.map(node => node.kind)).toEqual([
      'brain_market',
      'concept',
    ]);
  });

  it('rejects an unknown group on a preview node instead of folding it into Unclassified', () => {
    expect(
      graphPreviewSchema.safeParse({
        scope: 'accepted',
        nodes: [{ id: 'brain:icp', kind: 'icp', label: 'ICP', group: 'markets' }],
        edges: [],
        caps: { nodes: 1, edges: 0 },
        coverage: {
          node_count: 1,
          edge_count: 0,
          node_total: 1,
          edge_total: 0,
          truncated: false,
        },
      }).success
    ).toBe(false);
  });

  it('counts a typed preview node under its filing group, before today’s groups', () => {
    expect(
      legendGroupsForDrawn([
        { kind: 'person' },
        { kind: 'brain_market' },
        { kind: 'brain_story' },
        { kind: 'brain_market' },
      ]).map(group => [group.key, group.label, group.count])
    ).toEqual([
      ['brain_market', 'Market', 2],
      ['brain_story', 'Story', 1],
      ['person', 'People', 1],
    ]);
  });

  it('places an organization by its accepted role, with self before competitor before customer', () => {
    expect(roleGroup(['customer', 'competitor'])).toBe('role_competitor');
    expect(roleGroup(['partner', 'prospect'])).toBe('role_prospect');
    expect(roleGroup(['prospect', 'customer'])).toBe('role_customer');
    expect(roleGroup(['competitor', 'self', 'customer'])).toBe('role_self');
    expect(roleGroup(['vendor'])).toBe('role_other');
    expect(roleGroup(['investor', 'partner'])).toBe('role_partner');
  });

  it('ignores a proposed role and the unknown placeholder', () => {
    const valid = null;
    expect(
      roleGroup([{ role: 'competitor', status: 'proposed', valid_from: valid, valid_to: valid }])
    ).toBe('role_none');
    expect(
      roleGroup([
        { role: 'competitor', status: 'proposed', valid_from: valid, valid_to: valid },
        { role: 'customer', status: 'accepted', valid_from: valid, valid_to: valid },
      ])
    ).toBe('role_customer');
    expect(roleGroup(['unknown'])).toBe('role_none');
    expect(roleGroup(null)).toBe('role_none');
  });

  it('filters statement intervals at one evaluation instant and preserves preview strings', () => {
    const now = Date.parse('2026-11-01T12:00:00Z');
    for (const interval of [
      { valid_to: '2026-11-01T12:00:00Z' },
      { valid_from: '2026-11-02T00:00:00Z' },
      { valid_to: 'bad date' },
      { valid_from: '2026-11-02T00:00:00Z', valid_to: '2026-10-01T00:00:00Z' },
    ])
      expect(roleGroup([{ role: 'self', status: 'accepted', ...interval }], now)).toBe('role_none');
    expect(
      roleGroup([{ role: 'customer', status: 'accepted', valid_from: '2026-10-01T00:00:00Z' }], now)
    ).toBe('role_customer');
    expect(roleGroup(['self'], now)).toBe('role_self');
  });

  it('keeps people in their own group whatever roles they carry', () => {
    expect(businessKind('person', ['competitor'])).toBe('person');
  });

  it('keeps every other wire value as itself and never invents a group', () => {
    expect(businessKind('person')).toBe('person');
    expect(businessKind('fact')).toBe('fact');
    // A label the taxonomy does not contain is unclassified, not silently a group.
    expect(businessKind('portal_thing')).toBe('unclassified');
  });

  it('paints organization nodes in their role group on the bounded preview', () => {
    const preview = graphPreviewSchema.parse({
      scope: 'accepted',
      nodes: [
        { id: 'entity:company:acme', kind: 'company', label: 'Acme' },
        { id: 'claim_type:pricing', kind: 'concept', label: 'Pricing' },
        { id: 'page:buildium', kind: 'account', label: 'Buildium', roles: ['competitor'] },
      ],
      edges: [
        {
          src: 'page:buildium',
          dst: 'entity:company:acme',
          kind: 'link',
          predicate: 'competes_with',
        },
      ],
      caps: { nodes: 3, edges: 1 },
      coverage: {
        node_count: 3,
        edge_count: 1,
        node_total: 3,
        edge_total: 1,
        truncated: false,
      },
    });
    expect(previewGraphModel(preview)?.nodes.map(node => node.kind)).toEqual([
      'role_none',
      'concept',
      'role_competitor',
    ]);
  });

  it('counts a legacy company node and an account node as one Organizations legend entry', () => {
    const legend = legendGroupsForDrawn([
      { kind: 'company' },
      { kind: 'account' },
      { kind: 'role_competitor' },
      { kind: 'mystery' },
    ]);
    expect(legend.map(group => [group.key, group.label, group.count])).toEqual([
      ['role_competitor', 'Competitors', 1],
      ['role_none', 'Organizations', 2],
      ['unclassified', 'Unclassified', 1],
    ]);
    expect(legend[1]?.swatchClassName).toBe('company-brain-group-dot is-role_none');
  });
});
