import { describe, expect, it } from 'vitest';

import {
  projectBeliefChain,
  projectKnowledgeGraph,
  type KnowledgeGraphNode,
} from '@/data/knowledgeGraphProjection';
import type {
  KnowledgeClaim,
  KnowledgeClaimDetail,
  KnowledgeRelationship,
} from '@/data/organizationKnowledge';
import {
  knowledgeGraphEdgeLabelPoint,
  knowledgeGraphEdgePath,
  resolveKnowledgeGraphEdgeLabelPoints,
  resolveKnowledgeGraphLayout,
} from './knowledgeGraphLayout';

function claim(
  overrides: Partial<KnowledgeClaim> & Pick<KnowledgeClaim, 'claim_id'>
): KnowledgeClaim {
  return {
    projection_id: `projection-${overrides.claim_id}`,
    object_type: 'company_research',
    subject_ref: `subject:${overrides.claim_id}`,
    text: `Claim ${overrides.claim_id}`,
    authority: { key: 'fixture_policy', type: 'deterministic_policy', version: 'v1' },
    epistemic_class: 'asserted',
    revision_number: 1,
    context_dimensions: {},
    as_of: '2026-09-01T12:00:00Z',
    valid_until: null,
    evidence: [
      {
        evidence_id: `evidence-${overrides.claim_id}`,
        source_type: 'approved_document',
        source_ref: `document-${overrides.claim_id}`,
        observed_at: '2026-09-01T11:00:00Z',
      },
    ],
    contradiction_refs: [],
    ...overrides,
  };
}

function relationship(
  id: string,
  source: string,
  target: string,
  relationship_type = 'informs'
): KnowledgeRelationship {
  return {
    id,
    source_projection_id: source,
    target_projection_id: target,
    relationship_type,
  };
}

describe('projectKnowledgeGraph', () => {
  it('maps claims and typed relationships into a canvas model', () => {
    const claims = [
      claim({ claim_id: 'a', projection_id: 'projection-a', object_type: 'company_research' }),
      claim({ claim_id: 'b', projection_id: 'projection-b', object_type: 'product_catalog' }),
      claim({ claim_id: 'c', projection_id: 'projection-c', object_type: 'company_research' }),
    ];
    const relationships = [
      relationship('edge-1', 'projection-a', 'projection-b', 'supports'),
      relationship('edge-2', 'projection-a', 'projection-c', 'informs'),
    ];

    const model = projectKnowledgeGraph({ claims, relationships });

    expect(model.nodes.map(node => node.id)).toEqual([
      'projection-a',
      'projection-b',
      'projection-c',
    ]);
    expect(model.nodes[0]).toMatchObject({
      claimId: 'a',
      objectType: 'company_research',
      objectTypeLabel: 'Company Research',
      evidenceCount: 1,
      connectionCount: 2,
    });
    expect(model.nodes[1].connectionCount).toBe(1);
    expect(model.edges).toEqual([
      {
        id: 'edge-1',
        source: 'projection-a',
        target: 'projection-b',
        relationshipType: 'supports',
        relationshipLabel: 'Supports',
        evidenceRevisionId: null,
      },
      {
        id: 'edge-2',
        source: 'projection-a',
        target: 'projection-c',
        relationshipType: 'informs',
        relationshipLabel: 'Informs',
        evidenceRevisionId: null,
      },
    ]);
    expect(model.objectTypes).toEqual([
      { objectType: 'company_research', label: 'Company Research', count: 2 },
      { objectType: 'product_catalog', label: 'Product Catalog', count: 1 },
    ]);
    expect(model.relationshipTypes).toEqual([
      { relationshipType: 'informs', label: 'Informs', count: 1 },
      { relationshipType: 'supports', label: 'Supports', count: 1 },
    ]);
    expect(model.droppedRelationshipCount).toBe(0);
  });

  it('never paints effect records as nodes (Ruling 2 mirror filter)', () => {
    const claims = [
      claim({ claim_id: 'real', projection_id: 'projection-real' }),
      claim({
        claim_id: 'outcome',
        projection_id: 'projection-outcome',
        claim_type: 'governed_action_outcome',
        object_type: 'capability_invocation_receipt',
      }),
      claim({
        claim_id: 'relation',
        projection_id: 'projection-relation',
        claim_type: 'action_informed_by_claim',
      }),
    ];
    const relationships = [
      relationship('edge-1', 'projection-outcome', 'projection-real', 'action_informed_by_claim'),
    ];

    const model = projectKnowledgeGraph({ claims, relationships });

    expect(model.nodes.map(node => node.id)).toEqual(['projection-real']);
    expect(model.edges).toEqual([]);
    expect(model.droppedRelationshipCount).toBe(1);
  });

  it('drops relationships whose endpoint is not on the loaded page, and counts them', () => {
    const claims = [claim({ claim_id: 'a', projection_id: 'projection-a' })];
    const relationships = [
      relationship('edge-1', 'projection-a', 'projection-off-page'),
      relationship('edge-2', 'projection-off-page', 'projection-a'),
    ];

    const model = projectKnowledgeGraph({ claims, relationships });

    expect(model.edges).toEqual([]);
    expect(model.nodes[0].connectionCount).toBe(0);
    expect(model.droppedRelationshipCount).toBe(2);
  });

  it('is order-independent: permuted input produces the same model', () => {
    const claims = [
      claim({ claim_id: 'b', projection_id: 'projection-b', object_type: 'product_catalog' }),
      claim({ claim_id: 'a', projection_id: 'projection-a' }),
      claim({ claim_id: 'c', projection_id: 'projection-c' }),
    ];
    const relationships = [
      relationship('edge-2', 'projection-a', 'projection-c'),
      relationship('edge-1', 'projection-b', 'projection-a', 'supports'),
    ];
    const forward = projectKnowledgeGraph({ claims, relationships });
    const reversed = projectKnowledgeGraph({
      claims: [...claims].reverse(),
      relationships: [...relationships].reverse(),
    });

    expect(reversed).toEqual(forward);
  });
});

describe('projectBeliefChain', () => {
  const baseDetail = (overrides: Partial<KnowledgeClaimDetail> = {}): KnowledgeClaimDetail => ({
    requested_claim_id: 'a',
    requested_revision_status: 'current',
    claim: claim({ claim_id: 'a' }),
    relationships: [],
    outcome_lineage: [],
    ...overrides,
  });

  it('extracts evidence, fact, action, and outcome steps from a recorded lineage', () => {
    const detail = baseDetail({
      outcome_lineage: [
        {
          relationship_id: 'outcome-1',
          outcome_claim: {
            claim_id: 'outcome-1',
            projection_id: 'projection-outcome-1',
            text: 'The lead received the escalation.',
            occurred_at: '2026-09-02T10:00:00Z',
            authority: { key: 'fixture', type: 'deterministic_policy', version: 'v1' },
          },
          observation: {
            observation_id: 'observation-1',
            kind: 'action_outcome',
            occurred_at: '2026-09-02T09:50:00Z',
            observed_at: '2026-09-02T10:00:00Z',
            authoritative_source: { ledger: 'fixture', outcome_ref: 'outcome-1' },
            execution: {
              type: 'workflow',
              label: 'Escalation watch',
              run_ref: 'run-1',
              step_ref: 'step-1',
            },
          },
          action: {
            label: 'Escalation sent',
            status: 'completed',
            effect: 'local_write',
            mode: 'automatic',
            receipt_ref: 'receipt-1',
          },
          context: { receipt_ref: 'context-1' },
          evidence: [
            {
              evidence_id: 'evidence-outcome-1',
              source_type: 'aria_action_outcome_evidence',
              source_ref: 'receipt-1',
              observed_at: '2026-09-02T10:00:00Z',
            },
          ],
          owner_action: null,
        },
      ],
    });

    const chain = projectBeliefChain(detail);

    expect(chain.hasRecordedOutcome).toBe(true);
    expect(chain.steps.map(step => step.kind)).toEqual(['evidence', 'fact', 'action', 'outcome']);
    expect(chain.steps.map(step => step.empty)).toEqual([false, false, false, false]);
    expect(chain.steps[0].detail).toBe('1 cited source · Approved Document');
    expect(chain.steps[2]).toMatchObject({
      title: 'Escalation sent',
      detail: 'Completed · Escalation watch',
      occurredAt: '2026-09-02T09:50:00Z',
    });
    expect(chain.steps[3]).toMatchObject({
      title: 'The lead received the escalation.',
      evidence: [expect.objectContaining({ evidence_id: 'evidence-outcome-1' })],
    });
  });

  it('returns explicit empty action and outcome steps when no lineage is recorded', () => {
    const chain = projectBeliefChain(baseDetail());

    expect(chain.hasRecordedOutcome).toBe(false);
    expect(chain.steps.map(step => step.kind)).toEqual(['evidence', 'fact', 'action', 'outcome']);
    expect(chain.steps[2]).toMatchObject({
      title: 'No recorded action used this claim',
      empty: true,
    });
    expect(chain.steps[3]).toMatchObject({ title: 'No recorded outcome', empty: true });
  });

  it('marks absent evidence honestly instead of inventing a source', () => {
    const detail = baseDetail({ claim: claim({ claim_id: 'a', evidence: [] }) });

    const chain = projectBeliefChain(detail);

    expect(chain.steps[0]).toMatchObject({
      detail: 'No cited source is recorded',
      empty: true,
      occurredAt: null,
    });
  });
});

describe('resolveKnowledgeGraphLayout', () => {
  const nodes: KnowledgeGraphNode[] = [
    {
      id: 'projection-a',
      claimId: 'a',
      text: 'A',
      objectType: 'company_research',
      objectTypeLabel: 'Company Research',
      subjectRef: 'a',
      epistemicClass: 'asserted',
      evidenceCount: 1,
      connectionCount: 1,
      asOf: '2026-09-01T12:00:00Z',
      anchorRefs: [],
    },
    {
      id: 'projection-b',
      claimId: 'b',
      text: 'B',
      objectType: 'product_catalog',
      objectTypeLabel: 'Product Catalog',
      subjectRef: 'b',
      epistemicClass: 'asserted',
      evidenceCount: 1,
      connectionCount: 1,
      asOf: '2026-09-01T12:00:00Z',
      anchorRefs: [],
    },
    {
      id: 'projection-c',
      claimId: 'c',
      text: 'C',
      objectType: 'company_research',
      objectTypeLabel: 'Company Research',
      subjectRef: 'c',
      epistemicClass: 'asserted',
      evidenceCount: 1,
      connectionCount: 0,
      asOf: '2026-09-01T12:00:00Z',
      anchorRefs: [],
    },
  ];

  it('produces identical coordinates for identical input, in any input order', () => {
    const forward = resolveKnowledgeGraphLayout(nodes);
    const reversed = resolveKnowledgeGraphLayout([...nodes].reverse());

    expect(reversed).toEqual(forward);
    expect(resolveKnowledgeGraphLayout(nodes)).toEqual(forward);
  });

  it('places every node once, inside its group, with stable group order', () => {
    const layout = resolveKnowledgeGraphLayout(nodes);

    expect(layout.groups.map(group => group.objectType)).toEqual([
      'company_research',
      'product_catalog',
    ]);
    expect(layout.nodes.map(node => node.id)).toEqual([
      'projection-a',
      'projection-c',
      'projection-b',
    ]);
    const positions = new Set(layout.nodes.map(node => `${node.x},${node.y}`));
    expect(positions.size).toBe(layout.nodes.length);
    for (const node of layout.nodes) {
      const group = layout.groups.find(
        candidate =>
          candidate.objectType ===
          nodes.find(candidateNode => candidateNode.id === node.id)!.objectType
      )!;
      expect(node.x).toBeGreaterThanOrEqual(group.x);
      expect(node.y).toBeGreaterThanOrEqual(group.y);
      expect(node.x + node.width).toBeLessThanOrEqual(group.x + group.width);
      expect(node.y + node.height).toBeLessThanOrEqual(group.y + group.height);
    }
  });

  it('returns an empty layout for an empty node set', () => {
    expect(resolveKnowledgeGraphLayout([])).toEqual({
      width: 0,
      height: 0,
      nodes: [],
      groups: [],
    });
  });

  it('places edge labels off the node cards and spreads parallel edges', () => {
    const layoutNodes = [
      { id: 'a', x: 0, y: 0, width: 164, height: 52 },
      { id: 'b', x: 600, y: 0, width: 164, height: 52 },
    ];
    const points = resolveKnowledgeGraphEdgeLabelPoints(layoutNodes, [
      { id: 'edge-1', source: 'a', target: 'b', labelWidth: 80 },
      { id: 'edge-2', source: 'a', target: 'b', labelWidth: 80 },
    ]);

    expect(points.size).toBe(2);
    expect(points.get('edge-1')).not.toEqual(points.get('edge-2'));
    for (const point of points.values()) {
      expect(point.x).toBeGreaterThan(164);
      expect(point.x).toBeLessThan(600);
      expect(point.y).toBeGreaterThan(0);
      expect(point.y).toBeLessThan(52);
    }
  });

  it('anchors edge paths and labels between the two node centers', () => {
    const layout = resolveKnowledgeGraphLayout(nodes);
    const source = layout.nodes[0];
    const target = layout.nodes[1];

    expect(knowledgeGraphEdgePath(source, target)).toMatch(/^M .* C .*$/);
    expect(knowledgeGraphEdgeLabelPoint(source, target)).toEqual({
      x: (source.x + source.width / 2 + target.x + target.width / 2) / 2,
      y: (source.y + source.height / 2 + target.y + target.height / 2) / 2,
    });
  });
});
