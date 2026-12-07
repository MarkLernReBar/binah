import type {
  KnowledgeClaim,
  KnowledgeClaimDetail,
  KnowledgeEvidence,
  KnowledgeRelationship,
} from '@/data/organizationKnowledge';

/**
 * Documented MIRRORS of the server-side graph-admission authority in
 * `backend/organization_knowledge/effect_ledger.py` (Ruling 2: governed
 * actions are not knowledge nodes). That module is the single authority for
 * which claim/object types record an action; these copies exist only so the
 * Brain canvas never paints an action record as a node even when a payload
 * carries one. Keep the two lists in sync with that file.
 */
export const EFFECT_RECORD_CLAIM_TYPES = [
  'governed_action_outcome',
  'action_informed_by_claim',
] as const;

export const EFFECT_RECORD_OBJECT_TYPES = [
  'aria_action_outcome',
  'capability_action',
  'capability_invocation_receipt',
] as const;

export function isEffectRecordClaim(
  claim: Pick<KnowledgeClaim, 'claim_type' | 'object_type'>
): boolean {
  const claimType = claim.claim_type ?? '';
  const objectType = claim.object_type ?? '';
  return (
    (EFFECT_RECORD_CLAIM_TYPES as readonly string[]).includes(claimType) ||
    (EFFECT_RECORD_OBJECT_TYPES as readonly string[]).includes(objectType)
  );
}

/**
 * The single adapter between an organization-knowledge read shape and the
 * Brain connected canvas.
 *
 * A future nightly graph-snapshot read model will carry nodes and edges in its
 * own payload (`nightly_graph_snapshot_read_model_for_the_knowledge_wiki_graph`,
 * deliberately no HTTP API yet). When that read lands, change the argument type
 * of `projectKnowledgeGraph` to the snapshot payload and keep
 * `KnowledgeGraphModel` as the canvas contract, so `KnowledgeGraphCanvas` never
 * learns where the graph came from.
 */
export type KnowledgeGraphNode = {
  /** Projection id: the stable endpoint every relationship references. */
  id: string;
  claimId: string;
  text: string;
  objectType: string;
  objectTypeLabel: string;
  subjectRef: string;
  epistemicClass: string;
  evidenceCount: number;
  connectionCount: number;
  asOf: string;
  anchorRefs: string[];
};

export type KnowledgeGraphEdge = {
  id: string;
  source: string;
  target: string;
  relationshipType: string;
  relationshipLabel: string;
  evidenceRevisionId: string | null;
};

export type KnowledgeGraphTypeSummary = {
  objectType: string;
  label: string;
  count: number;
};

export type KnowledgeGraphRelationshipSummary = {
  relationshipType: string;
  label: string;
  count: number;
};

export type KnowledgeGraphModel = {
  nodes: KnowledgeGraphNode[];
  edges: KnowledgeGraphEdge[];
  objectTypes: KnowledgeGraphTypeSummary[];
  relationshipTypes: KnowledgeGraphRelationshipSummary[];
  /** Relationships whose endpoints are not on the loaded page; dropped by design. */
  droppedRelationshipCount: number;
};

export type KnowledgeBeliefStepKind = 'evidence' | 'fact' | 'action' | 'outcome';

export type KnowledgeBeliefStep = {
  id: string;
  kind: KnowledgeBeliefStepKind;
  title: string;
  detail: string;
  occurredAt: string | null;
  evidence: KnowledgeEvidence[];
  /** True when the chain records an explicit absence instead of a fact. */
  empty: boolean;
};

export type KnowledgeBeliefChain = {
  steps: KnowledgeBeliefStep[];
  hasRecordedOutcome: boolean;
};

/** Shared label rule: snake_case and kebab-case tokens become title case. */
export function humanizeKnowledgeToken(value: string): string {
  return value.replaceAll(/[_-]+/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase());
}

function summarize(values: string[]): Array<{ key: string; count: number }> {
  const counts = new Map<string, number>();
  for (const value of values) {
    counts.set(value, (counts.get(value) ?? 0) + 1);
  }
  return [...counts.entries()]
    .map(([key, count]) => ({ key, count }))
    .sort((left, right) => right.count - left.count || left.key.localeCompare(right.key));
}

export function projectKnowledgeGraph(payload: {
  claims: KnowledgeClaim[];
  relationships: KnowledgeRelationship[];
}): KnowledgeGraphModel {
  // Ruling 2: effect records are citable by claims, never graph nodes.
  const claims = [...payload.claims]
    .filter(claim => !isEffectRecordClaim(claim))
    .sort((left, right) => left.projection_id.localeCompare(right.projection_id));
  const nodeIds = new Set(claims.map(claim => claim.projection_id));
  const edges = [...payload.relationships]
    .filter(
      (relationship: KnowledgeRelationship) =>
        nodeIds.has(relationship.source_projection_id) &&
        nodeIds.has(relationship.target_projection_id)
    )
    .sort((left, right) => left.id.localeCompare(right.id))
    .map(relationship => ({
      id: relationship.id,
      source: relationship.source_projection_id,
      target: relationship.target_projection_id,
      relationshipType: relationship.relationship_type,
      relationshipLabel: humanizeKnowledgeToken(relationship.relationship_type),
      evidenceRevisionId: relationship.evidence_revision_id ?? null,
    }));
  const degree = new Map<string, number>();
  for (const edge of edges) {
    degree.set(edge.source, (degree.get(edge.source) ?? 0) + 1);
    degree.set(edge.target, (degree.get(edge.target) ?? 0) + 1);
  }
  const nodes = claims.map(claim => ({
    id: claim.projection_id,
    claimId: claim.claim_id,
    text: claim.text,
    objectType: claim.object_type,
    objectTypeLabel: humanizeKnowledgeToken(claim.object_type),
    subjectRef: claim.subject_ref,
    epistemicClass: claim.epistemic_class,
    evidenceCount: claim.evidence.length,
    connectionCount: degree.get(claim.projection_id) ?? 0,
    asOf: claim.as_of,
    anchorRefs: claim.anchor_refs ?? [],
  }));
  return {
    nodes,
    edges,
    objectTypes: summarize(nodes.map(node => node.objectType)).map(summary => ({
      objectType: summary.key,
      label: humanizeKnowledgeToken(summary.key),
      count: summary.count,
    })),
    relationshipTypes: summarize(edges.map(edge => edge.relationshipType)).map(summary => ({
      relationshipType: summary.key,
      label: humanizeKnowledgeToken(summary.key),
      count: summary.count,
    })),
    droppedRelationshipCount: payload.relationships.length - edges.length,
  };
}

/**
 * The chain of belief the detail rail renders: cited evidence, the accepted
 * fact, the recorded action, and the recorded outcome. Absence is explicit —
 * a claim with no recorded lineage still returns action and outcome steps that
 * say so, so the rail never invents a cause or a result.
 */
export function projectBeliefChain(detail: KnowledgeClaimDetail): KnowledgeBeliefChain {
  const claim: KnowledgeClaim = detail.claim;
  const evidence = claim.evidence ?? [];
  const steps: KnowledgeBeliefStep[] = [
    {
      id: `${claim.claim_id}:evidence`,
      kind: 'evidence',
      title: 'Evidence',
      detail: evidence.length
        ? `${evidence.length} cited ${evidence.length === 1 ? 'source' : 'sources'} · ${humanizeKnowledgeToken(evidence[0].source_type)}`
        : 'No cited source is recorded',
      occurredAt: evidence[0]?.observed_at ?? null,
      evidence,
      empty: !evidence.length,
    },
    {
      id: `${claim.claim_id}:fact`,
      kind: 'fact',
      title: 'Accepted fact',
      detail: claim.text,
      occurredAt: claim.as_of,
      evidence: [],
      empty: false,
    },
  ];
  const lineage = detail.outcome_lineage ?? [];
  for (const record of lineage) {
    steps.push({
      id: `${record.relationship_id}:action`,
      kind: 'action',
      title: record.action.label,
      detail: `${humanizeKnowledgeToken(record.action.status)} · ${record.observation.execution.label}`,
      occurredAt: record.observation.occurred_at,
      evidence: [],
      empty: false,
    });
    steps.push({
      id: `${record.relationship_id}:outcome`,
      kind: 'outcome',
      title: record.outcome_claim.text,
      detail: humanizeKnowledgeToken(record.action.status),
      occurredAt: record.outcome_claim.occurred_at,
      evidence: record.evidence ?? [],
      empty: false,
    });
  }
  if (!lineage.length) {
    steps.push(
      {
        id: `${claim.claim_id}:action`,
        kind: 'action',
        title: 'No recorded action used this claim',
        detail:
          'The brain will keep that connection unknown until an authorized outcome is recorded.',
        occurredAt: null,
        evidence: [],
        empty: true,
      },
      {
        id: `${claim.claim_id}:outcome`,
        kind: 'outcome',
        title: 'No recorded outcome',
        detail:
          'The brain will keep that result unknown until an authorized observation is recorded.',
        occurredAt: null,
        evidence: [],
        empty: true,
      }
    );
  }
  return { steps, hasRecordedOutcome: lineage.length > 0 };
}
