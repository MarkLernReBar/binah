import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, expect, it, vi } from 'vitest';

import { projectKnowledgeGraph, type KnowledgeGraphModel } from '@/data/knowledgeGraphProjection';
import type {
  KnowledgeClaim,
  KnowledgeClaimDetail,
  KnowledgeRelationship,
} from '@/data/organizationKnowledge';
import {
  KnowledgeGraphCanvas,
  KnowledgeGraphDetailRail,
  KnowledgeGraphList,
} from './KnowledgeGraphCanvas';

// The list and rail render bare, so the display-zone hook is mocked: no session query runs here.
const displayZone = vi.hoisted(() => ({ current: 'America/Los_Angeles' as string | undefined }));
vi.mock('@/lib/time/useDisplayTimeZone', () => ({
  useDisplayTimeZone: (fallback?: string) => displayZone.current ?? fallback,
}));

/** 05:00Z on Mar 10 is Mar 10 in New York (the runner zone) and Mar 9 in Los Angeles. */
const LATE_EVENING_LA = '2026-03-10T05:00:00Z';

function claim(
  claimId: string,
  objectType: string,
  overrides: Partial<KnowledgeClaim> = {}
): KnowledgeClaim {
  return {
    claim_id: claimId,
    projection_id: `projection-${claimId}`,
    object_type: objectType,
    subject_ref: `subject:${claimId}`,
    text: `Claim ${claimId}`,
    authority: { key: 'fixture_policy', type: 'deterministic_policy', version: 'v1' },
    epistemic_class: 'asserted',
    revision_number: 1,
    context_dimensions: {},
    as_of: '2026-09-01T12:00:00Z',
    valid_until: null,
    evidence: [
      {
        evidence_id: `evidence-${claimId}`,
        source_type: 'approved_document',
        source_ref: `document-${claimId}`,
        observed_at: '2026-09-01T11:00:00Z',
      },
    ],
    contradiction_refs: [],
    ...overrides,
  };
}

const relationships: KnowledgeRelationship[] = [
  {
    id: 'edge-1',
    source_projection_id: 'projection-a',
    target_projection_id: 'projection-b',
    relationship_type: 'supports',
  },
  {
    id: 'edge-2',
    source_projection_id: 'projection-b',
    target_projection_id: 'projection-c',
    relationship_type: 'informs',
  },
];

function buildModel(): KnowledgeGraphModel {
  return projectKnowledgeGraph({
    claims: [
      claim('a', 'company_research'),
      claim('b', 'product_catalog'),
      claim('c', 'company_research'),
    ],
    relationships,
  });
}

const detailWithLineage: KnowledgeClaimDetail = {
  requested_claim_id: 'a',
  requested_revision_status: 'current',
  claim: claim('a', 'company_research'),
  relationships: [],
  outcome_lineage: [
    {
      relationship_id: 'outcome-a',
      outcome_claim: {
        claim_id: 'outcome-a',
        projection_id: 'projection-outcome-a',
        text: 'The lead received the escalation.',
        occurred_at: '2026-09-02T10:00:00Z',
        authority: { key: 'fixture', type: 'deterministic_policy', version: 'v1' },
      },
      observation: {
        observation_id: 'observation-a',
        kind: 'action_outcome',
        occurred_at: '2026-09-02T09:50:00Z',
        observed_at: '2026-09-02T10:00:00Z',
        authoritative_source: { ledger: 'fixture', outcome_ref: 'outcome-a' },
        execution: {
          type: 'workflow',
          label: 'Escalation watch',
          run_ref: 'run-a',
          step_ref: 'step-a',
        },
      },
      action: {
        label: 'Escalation sent',
        status: 'completed',
        effect: 'local_write',
        mode: 'automatic',
        receipt_ref: 'receipt-a',
      },
      context: { receipt_ref: 'context-a' },
      evidence: [
        {
          evidence_id: 'evidence-outcome-a',
          source_type: 'aria_action_outcome_evidence',
          source_ref: 'receipt-a',
          observed_at: '2026-09-02T10:00:00Z',
        },
      ],
      owner_action: null,
    },
  ],
};

describe('KnowledgeGraphCanvas', () => {
  it('renders a page-scoped empty state that does not claim the company has no knowledge', () => {
    render(
      <KnowledgeGraphCanvas
        model={projectKnowledgeGraph({ claims: [], relationships: [] })}
        onSelectClaim={vi.fn()}
        onSelectType={vi.fn()}
      />
    );

    expect(screen.getByRole('region', { name: 'Knowledge map' })).toBeVisible();
    expect(screen.getByText('No knowledge to map on this page')).toBeVisible();
    expect(screen.queryByText(/no accepted knowledge to map yet/i)).not.toBeInTheDocument();
  });

  it('keeps a single tab stop and roves node focus with the arrow keys', async () => {
    const user = userEvent.setup();
    const onSelectClaim = vi.fn();
    render(
      <KnowledgeGraphCanvas
        model={buildModel()}
        onSelectClaim={onSelectClaim}
        onSelectType={vi.fn()}
      />
    );

    const nodes = screen.getAllByRole('button', { name: /^Select knowledge:/ });
    expect(nodes).toHaveLength(3);
    expect(nodes.filter(node => node.getAttribute('tabindex') === '0')).toHaveLength(1);

    nodes[0].focus();
    await user.keyboard('{ArrowRight}');
    expect(nodes[1]).toHaveFocus();
    await user.keyboard('{End}');
    expect(nodes[2]).toHaveFocus();
    await user.keyboard('{Home}');
    expect(nodes[0]).toHaveFocus();
    await user.keyboard('{Enter}');
    expect(onSelectClaim).toHaveBeenCalledWith('a');
  });

  it('renders a read-only graph without focusable controls for a decorative backdrop', () => {
    render(
      <KnowledgeGraphCanvas
        model={buildModel()}
        readOnly
        onSelectClaim={vi.fn()}
        onSelectType={vi.fn()}
      />
    );

    expect(screen.queryByRole('button', { name: 'Zoom in' })).toBeNull();
    const nodes = screen.getAllByRole('button', { name: /^Select knowledge:/ });
    expect(nodes).toHaveLength(3);
    expect(nodes.every(node => (node as HTMLButtonElement).disabled)).toBe(true);
  });
});

describe('KnowledgeGraphList', () => {
  it('lists nodes and typed connections and selects a node from its row', async () => {
    const user = userEvent.setup();
    const onSelectClaim = vi.fn();
    render(<KnowledgeGraphList model={buildModel()} onSelectClaim={onSelectClaim} />);

    expect(screen.getByRole('region', { name: 'Knowledge graph nodes' })).toBeVisible();
    const connections = screen.getByRole('region', { name: 'Knowledge graph connections' });
    expect(connections).toBeVisible();
    await waitFor(() => expect(connections).toHaveTextContent('Supports'));
    await waitFor(() => expect(connections).toHaveTextContent('Informs'));

    const nodes = screen.getByRole('region', { name: 'Knowledge graph nodes' });
    await user.click(await within(nodes).findByText('Claim a'));
    expect(onSelectClaim).toHaveBeenCalledWith('a');
  });
});

describe('Knowledge map dates in the viewer display zone', () => {
  const late = () =>
    claim('a', 'company_research', {
      as_of: LATE_EVENING_LA,
      usage: { count: 2, last_used_at: LATE_EVENING_LA },
    });

  it('names the zone in the Last seen header above unlabelled dates', async () => {
    const model = projectKnowledgeGraph({ claims: [late()], relationships: [] });
    render(<KnowledgeGraphList model={model} onSelectClaim={vi.fn()} />);

    const nodes = screen.getByRole('region', { name: 'Knowledge graph nodes' });
    expect(
      await within(nodes).findByRole('columnheader', { name: /^Last seen \(PT\)/ })
    ).toBeInTheDocument();
    expect(await within(nodes).findByText(/^Mar 9(, \d{4})?$/)).toBeInTheDocument();
  });

  it('labels the rail usage, evidence and chain dates with the display zone', () => {
    const lineage = structuredClone(detailWithLineage.outcome_lineage![0]!);
    lineage.observation.occurred_at = LATE_EVENING_LA;
    lineage.outcome_claim.occurred_at = LATE_EVENING_LA;
    const detail: KnowledgeClaimDetail = {
      ...detailWithLineage,
      claim: late(),
      outcome_lineage: [lineage],
    };
    render(
      <KnowledgeGraphDetailRail
        model={buildModel()}
        claim={detail.claim}
        detail={detail}
        detailLoading={false}
        detailError={false}
        onSelectClaim={vi.fn()}
        onOpenClaim={vi.fn()}
        onClearSelection={vi.fn()}
      />
    );

    expect(screen.getByText(/^Used 2 times · Mar 9(, \d{4})? PT$/)).toBeVisible();
    expect(screen.getByText(/ · Mar 9(, \d{4})? PT$/, { selector: 'p' })).toBeVisible();
    expect(
      screen.getAllByText(/^Mar 9(, \d{4})? PT$/, { selector: 'small' }).length
    ).toBeGreaterThan(0);
    expect(screen.queryByText(/Mar 10/)).toBeNull();
  });
});

describe('KnowledgeGraphDetailRail', () => {
  it('shows the chain of belief from a recorded lineage and clears the selection', async () => {
    const user = userEvent.setup();
    const onClearSelection = vi.fn();
    render(
      <KnowledgeGraphDetailRail
        model={buildModel()}
        claim={detailWithLineage.claim}
        detail={detailWithLineage}
        detailLoading={false}
        detailError={false}
        onSelectClaim={vi.fn()}
        onOpenClaim={vi.fn()}
        onClearSelection={onClearSelection}
      />
    );

    expect(screen.getByRole('complementary', { name: 'Map selection details' })).toBeVisible();
    expect(screen.getByRole('heading', { name: 'Chain of belief' })).toBeVisible();
    expect(screen.getByText('Escalation sent')).toBeVisible();
    expect(screen.getByText('The lead received the escalation.')).toBeVisible();

    await user.click(screen.getByRole('button', { name: 'Clear selection' }));
    expect(onClearSelection).toHaveBeenCalledTimes(1);
  });

  it('keeps an absent lineage explicit instead of inventing a cause', () => {
    const detail: KnowledgeClaimDetail = {
      requested_claim_id: 'a',
      requested_revision_status: 'current',
      claim: claim('a', 'company_research'),
      relationships: [],
      outcome_lineage: [],
    };
    render(
      <KnowledgeGraphDetailRail
        model={buildModel()}
        claim={detail.claim}
        detail={detail}
        detailLoading={false}
        detailError={false}
        onSelectClaim={vi.fn()}
        onOpenClaim={vi.fn()}
        onClearSelection={vi.fn()}
      />
    );

    expect(screen.getByText('No recorded action used this claim')).toBeVisible();
    expect(screen.getByText('No recorded outcome')).toBeVisible();
  });

  it('shows a skeleton while the accepted claim loads, then the error state', () => {
    const { rerender } = render(
      <KnowledgeGraphDetailRail
        model={buildModel()}
        detailLoading
        detailError={false}
        onSelectClaim={vi.fn()}
        onOpenClaim={vi.fn()}
        onClearSelection={vi.fn()}
      />
    );

    expect(screen.getByRole('complementary', { name: 'Map selection details' })).toBeVisible();
    expect(screen.queryByText('The lead received the escalation.')).toBeNull();

    rerender(
      <KnowledgeGraphDetailRail
        model={buildModel()}
        detailLoading={false}
        detailError
        onSelectClaim={vi.fn()}
        onOpenClaim={vi.fn()}
        onClearSelection={vi.fn()}
      />
    );
    expect(screen.getByText('This accepted claim is no longer available')).toBeVisible();
  });
});
