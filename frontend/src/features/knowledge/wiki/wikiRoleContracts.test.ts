import { describe, expect, it } from 'vitest';
import { readerFixture } from './companyBrainReaderFixtures';
import { catalogEntrySchema } from './wikiCatalogContracts';
import { graphPreviewSchema } from './wikiGraphPreviewContracts';

const base = readerFixture({ pageKey: 'article:acme', title: 'Acme' }).entry;
const entryWith = (roles?: unknown) =>
  catalogEntrySchema.safeParse({
    ...base,
    classification: { ...base.classification, type: 'account', ...(roles ? { roles } : {}) },
  });
const statement = { role: 'competitor', status: 'accepted', valid_from: null, valid_to: null };

describe('role wire contracts', () => {
  it('accepts a catalog entry with and without roles', () => {
    expect(entryWith().success).toBe(true);
    const parsed = entryWith([
      statement,
      { role: 'customer', status: 'proposed', valid_from: '2026-10-01T00:00:00Z', valid_to: null },
    ]);
    expect(parsed.success).toBe(true);
    expect(parsed.data?.classification.roles).toHaveLength(2);
    expect(entryWith().data?.classification).not.toHaveProperty('roles');
  });

  it.each([
    '2020-01-01T00:00:00+00:00',
    '2020-01-01T00:04:05.123456+00:00',
  ])('accepts canonical UTC role intervals from the public reader: %s', (start) => {
    const parsed = entryWith([{ ...statement, valid_from: start, valid_to: '2999-01-01T00:00:00+00:00' }]);
    expect(parsed.success).toBe(true);
    expect(parsed.data?.classification.roles?.[0]?.valid_from).toBe(start);
    expect(entryWith([{ ...statement, valid_from: '2020-01-01' }]).success).toBe(false);
    expect(entryWith([{ ...statement, valid_from: '2020-01-01T00:00:00' }]).success).toBe(false);
  });

  it('stays strict about a role statement', () => {
    expect(entryWith([{ ...statement, status: 'rejected' }]).success).toBe(false);
    expect(entryWith([{ ...statement, extra: true }]).success).toBe(false);
    expect(entryWith([{ role: 'competitor', status: 'accepted' }]).success).toBe(false);
  });

  it('retains distinct role-decision and member-binding provenance with closed types', () => {
    const id = '11111111-1111-4111-8111-111111111111';
    const provenance = {
      kind: 'accepted_member_brain_page_ref.v1',
      accepted_revision_id: id,
      source_revision_id: id,
      source_ref: 'source:binding',
      native_page_id: id,
      native_revision: {
        kind: 'native_unversioned',
        page_id: id,
        content_hash: 'hash',
        reason: 'immutable_revision_not_recorded',
      },
      native_authority: 'native_brain',
    };
    const value = {
      ...base,
      classification: {
        ...base.classification,
        roles: [{ ...statement, source_ref: 'operator:decision' }],
        role_provenance: provenance,
      },
    };
    expect(catalogEntrySchema.parse(value).classification.role_provenance).toEqual(provenance);
    expect(
      catalogEntrySchema.safeParse({
        ...value,
        classification: {
          ...value.classification,
          role_provenance: { ...provenance, unexpected: true },
        },
      }).success
    ).toBe(false);
    expect(
      catalogEntrySchema.safeParse({
        ...value,
        classification: { ...value.classification, role_provenance: null },
      }).success
    ).toBe(false);
  });

  const preview = (node: object, edge: object) =>
    graphPreviewSchema.safeParse({
      scope: 'accepted',
      nodes: [
        { id: 'a', kind: 'account', label: 'A', ...node },
        { id: 'b', kind: 'account', label: 'B' },
      ],
      edges: [{ src: 'a', dst: 'b', kind: 'link', ...edge }],
      caps: { nodes: 2, edges: 1 },
      coverage: { node_count: 2, edge_count: 1, node_total: 2, edge_total: 1, truncated: false },
    });

  it('accepts preview nodes and edges with and without roles and predicates', () => {
    expect(preview({}, {}).success).toBe(true);
    const rich = preview({ roles: ['competitor'] }, { predicate: 'competes_with' });
    expect(rich.success).toBe(true);
    expect(rich.data?.nodes[0]?.roles).toEqual(['competitor']);
    expect(rich.data?.edges[0]?.predicate).toBe('competes_with');
    expect(preview({}, {}).data?.nodes[0]).not.toHaveProperty('roles');
  });

  it('rejects a malformed preview role or an unknown preview key', () => {
    expect(preview({ roles: 'competitor' }, {}).success).toBe(false);
    expect(preview({ roles: [''] }, {}).success).toBe(false);
    expect(preview({ role: 'competitor' }, {}).success).toBe(false);
    expect(preview({}, { predicates: 'x' }).success).toBe(false);
  });
});
