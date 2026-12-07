/**
 * The belief chain as the demo draws it (demo:1000-1012): one bordered column of
 * numbered steps, each with a kind-coloured left rule, and a loop note at the end.
 * Interaction, fact, action, outcome. A step with nothing recorded stays visible
 * and says so; it never reads as an unknown filled in.
 */
import { useState, type ReactNode } from 'react';
import { Button, DcIcon } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import type { KnowledgeClaim, KnowledgeOutcomeLineage } from '@/data/organizationKnowledge';
import { EvidenceList } from './KnowledgeEvidenceList';
import {
  KnowledgeRecordDrawer,
  type KnowledgeQuotedInteraction,
  type KnowledgeRecordRef,
} from './KnowledgeRecordDrawer';
import {
  evidenceOpenLink,
  humanize,
  locatorLabel,
  shortDate,
  sourceLabel,
  subjectLabel,
} from './knowledgeFormat';

type StepKind = 'evidence' | 'fact' | 'action' | 'outcome';

type Step = {
  key: string;
  kind: StepKind;
  label: string;
  title: string;
  detail: ReactNode;
  record?: KnowledgeRecordRef;
  link?: { href: string; label: string } | null;
};

function interactionSteps(
  claim: KnowledgeClaim,
  interaction: KnowledgeQuotedInteraction | null,
  zone: string | undefined
): Step[] {
  if (interaction) {
    const locator = locatorLabel(claim.evidence[0]?.locator);
    return [
      {
        key: 'interaction',
        kind: 'evidence',
        label: 'Interaction',
        title: interaction.speaker || 'Recorded speaker',
        record: { kind: 'evidence', index: 0 },
        detail: (
          <>
            <blockquote>“{interaction.quote}”</blockquote>
            <small>Exact cited quote · {shortDate(claim.as_of, zone)}</small>
            {locator ? <small>{locator}</small> : null}
          </>
        ),
      },
    ];
  }
  return claim.evidence.map((item, index) => {
    const locator = locatorLabel(item.locator);
    return {
      key: `evidence-${item.evidence_id ?? item.id ?? index}`,
      kind: 'evidence',
      label: 'Interaction',
      title: sourceLabel(item.source_type),
      record: { kind: 'evidence', index },
      link: evidenceOpenLink(item),
      detail: (
        <>
          <p>{subjectLabel(item.source_ref)}</p>
          <small>{shortDate(item.observed_at, zone)}</small>
          {locator ? <small>{locator}</small> : null}
        </>
      ),
    };
  });
}

function factStep(claim: KnowledgeClaim): Step {
  return {
    key: 'fact',
    kind: 'fact',
    label: 'Fact',
    title: claim.text,
    record: { kind: 'fact' },
    detail: <p>Version {claim.revision_number} on record</p>,
  };
}

const NO_ACTION: Step = {
  key: 'action-none',
  kind: 'action',
  label: 'Action',
  title: 'No recorded action used this claim',
  detail: (
    <p>The record will keep that connection unknown until an authorized outcome is recorded.</p>
  ),
};

const NO_OUTCOME: Step = {
  key: 'outcome-none',
  kind: 'outcome',
  label: 'Outcome',
  title: 'No recorded outcome',
  detail: (
    <p>The record will keep that result unknown until an authorized observation is recorded.</p>
  ),
};

/** Each action is followed by the outcome it produced, so the chain reads in order. */
function lineageSteps(lineages: KnowledgeOutcomeLineage[], zone: string | undefined): Step[] {
  if (!lineages.length) return [NO_ACTION, NO_OUTCOME];
  return lineages.flatMap((lineage): Step[] => [
    {
      key: `action-${lineage.relationship_id}`,
      kind: 'action',
      label: 'Action',
      title: lineage.action.label,
      record: { kind: 'action', relationshipId: lineage.relationship_id },
      detail: (
        <p>
          {humanize(lineage.action.status)} · {lineage.observation.execution.label} ·{' '}
          {shortDate(lineage.observation.occurred_at, zone)}
        </p>
      ),
    },
    {
      key: `outcome-${lineage.relationship_id}`,
      kind: 'outcome',
      label: 'Outcome',
      title: lineage.outcome_claim.text,
      record: { kind: 'outcome', relationshipId: lineage.relationship_id },
      link: lineage.owner_action
        ? { href: lineage.owner_action.href, label: lineage.owner_action.action_label }
        : null,
      detail: (
        <>
          <p>
            {humanize(lineage.action.status)} · {shortDate(lineage.outcome_claim.occurred_at, zone)}
          </p>
          <EvidenceList evidence={lineage.evidence} />
        </>
      ),
    },
  ]);
}

type ChainProps = {
  claim: KnowledgeClaim;
  interaction: KnowledgeQuotedInteraction | null;
  outcomeLineage: KnowledgeOutcomeLineage[];
};

/** Keyed by claim, so an open record never outlives the claim it was opened from. */
export function KnowledgeBeliefChain(props: ChainProps) {
  return <BeliefChain key={props.claim.claim_id} {...props} />;
}

function BeliefChain({ claim, interaction, outcomeLineage }: ChainProps) {
  const [openRecord, setOpenRecord] = useState<KnowledgeRecordRef | null>(null);
  const zone = useDisplayTimeZone();
  const steps = [
    ...interactionSteps(claim, interaction, zone),
    factStep(claim),
    ...lineageSteps(outcomeLineage, zone),
  ];

  return (
    <>
      <div className="knowledge-chain-frame">
        <ol className="knowledge-chain" role="list" aria-label="Steps in this belief chain">
          {steps.map((step, index) => (
            <li className={`knowledge-chain-step is-${step.kind}`} key={step.key}>
              <span className="knowledge-chain-number" aria-hidden="true">
                {index + 1}
              </span>
              <div className="knowledge-chain-main">
                <p className="knowledge-chain-kind">{step.label}</p>
                <strong className="knowledge-chain-title">{step.title}</strong>
                <div className="knowledge-chain-detail">{step.detail}</div>
              </div>
              {step.record || step.link ? (
                <div className="knowledge-chain-actions">
                  {step.record ? (
                    <Button
                      layout="unstyled"
                      className="knowledge-chain-record-link rb-focus-ring"
                      aria-label={`Open record: ${step.title} (step ${index + 1})`}
                      onClick={() => setOpenRecord(step.record!)}
                    >
                      Open record
                    </Button>
                  ) : null}
                  {step.link ? (
                    <Button
                      label={step.link.label}
                      variant="ghost"
                      size="sm"
                      icon="arrow"
                      onClick={() => window.location.assign(step.link!.href)}
                    />
                  ) : null}
                </div>
              ) : null}
            </li>
          ))}
        </ol>
        <p className="knowledge-chain-loop">
          <DcIcon name="refresh" size={14} />
          <span>
            The outcome becomes evidence for the next version of this fact. That loop is the
            learning. No model weights move.
          </span>
        </p>
      </div>
      {openRecord ? (
        <KnowledgeRecordDrawer
          record={openRecord}
          context={{ claim, interaction, outcomeLineage }}
          onClose={() => setOpenRecord(null)}
        />
      ) : null}
    </>
  );
}
