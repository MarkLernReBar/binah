/**
 * Record drawer for the belief chain (demo:476-484, 1722-1730). "Open record" on a
 * chain step opens the record behind it: the cited interaction or evidence, the
 * fact with its versions, the action that used it, or the outcome that followed.
 *
 * Built from the shared Drawer's per-instance props only (width, header, footer,
 * contentStyle). The Drawer's own defaults are not changed. Internal references
 * (source refs, run refs, receipt refs) are never shown; the governed open link
 * is the only way out, as in the chain itself.
 */
import type { ReactNode } from 'react';
import { Button, DcIcon, Drawer } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import type {
  KnowledgeClaim,
  KnowledgeEvidence,
  KnowledgeOutcomeLineage,
} from '@/data/organizationKnowledge';
import { EvidenceList } from './KnowledgeEvidenceList';
import {
  evidenceOpenLink,
  humanize,
  locatorLabel,
  shortDate,
  subjectLabel,
} from './knowledgeFormat';

export type KnowledgeRecordRef =
  | { kind: 'evidence'; index: number }
  | { kind: 'fact' }
  | { kind: 'action'; relationshipId: string }
  | { kind: 'outcome'; relationshipId: string };

export type KnowledgeQuotedInteraction = { quote: string; speaker: string };

export type KnowledgeRecordContext = {
  claim: KnowledgeClaim;
  interaction: KnowledgeQuotedInteraction | null;
  outcomeLineage: KnowledgeOutcomeLineage[];
};

/** Width of the demo's record drawer (demo:477). Passed per instance, not a Drawer default. */
export const RECORD_DRAWER_WIDTH = 520;

type RecordFact = { label: string; value: string };

type RecordView = {
  title: string;
  body: ReactNode;
  link: { href: string; label: string } | null;
};

function Facts({ facts }: { facts: RecordFact[] }) {
  const shown = facts.filter(fact => fact.value);
  if (!shown.length) return null;
  return (
    <dl className="knowledge-record-facts">
      {shown.map(fact => (
        <div key={fact.label}>
          <dt>{fact.label}</dt>
          <dd>{fact.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function evidenceView(item: KnowledgeEvidence, zone: string | undefined): RecordView {
  return {
    title: 'Evidence record',
    link: evidenceOpenLink(item),
    body: (
      <>
        {item.excerpt ? (
          <blockquote className="knowledge-record-quote">
            {item.excerpt.speaker ? `${item.excerpt.speaker}: ` : ''}
            {item.excerpt.text}
          </blockquote>
        ) : null}
        <Facts
          facts={[
            { label: 'About', value: subjectLabel(item.source_ref) },
            { label: 'When', value: shortDate(item.observed_at, zone) },
            { label: 'Location', value: locatorLabel(item.locator) },
          ]}
        />
        <p className="knowledge-record-note">
          An evidence record is a snapshot of what happened, with its source and time. It does not
          change.
        </p>
      </>
    ),
  };
}

function interactionView(
  claim: KnowledgeClaim,
  interaction: KnowledgeQuotedInteraction,
  zone: string | undefined
): RecordView {
  const cited = claim.evidence[0];
  return {
    title: `Interaction record · ${interaction.speaker || 'Recorded speaker'}`,
    link: cited ? evidenceOpenLink(cited) : null,
    body: (
      <>
        <blockquote className="knowledge-record-quote">“{interaction.quote}”</blockquote>
        <Facts
          facts={[
            { label: 'When', value: shortDate(claim.as_of, zone) },
            { label: 'Location', value: locatorLabel(cited?.locator) },
          ]}
        />
        <p className="knowledge-record-note">
          An interaction record is a snapshot of what was said, with its source and time. It does
          not change.
        </p>
      </>
    ),
  };
}

type Version = NonNullable<KnowledgeClaim['history']>[number];

function isStale(validUntil: string | null | undefined): boolean {
  return Boolean(validUntil && new Date(validUntil).getTime() <= Date.now());
}

/** The API lists the current version inside `history`; add it only when it is missing. */
function versionsOf(claim: KnowledgeClaim): Version[] {
  const history = claim.history ?? [];
  const listed = history.some(
    version => version.status === 'current' || version.revision_number === claim.revision_number
  );
  const all = listed
    ? history
    : [
        {
          revision_id: `${claim.claim_id}-current`,
          revision_number: claim.revision_number,
          status: 'current' as const,
          text: claim.text,
          as_of: claim.as_of,
          valid_until: claim.valid_until,
          created_at: claim.as_of,
        },
        ...history,
      ];
  return [...all].sort((left, right) => right.revision_number - left.revision_number);
}

function factView(claim: KnowledgeClaim, zone: string | undefined): RecordView {
  const versions = versionsOf(claim);
  return {
    title: 'Fact record · versions',
    link: null,
    body: (
      <>
        <ol className="knowledge-record-versions">
          {versions.map(version => (
            <li key={version.revision_id}>
              <span>
                Version {version.revision_number} · {humanize(version.status)} ·{' '}
                {shortDate(version.created_at, zone)}
                {isStale(version.valid_until) ? ' · stale' : ''}
              </span>
              <strong>{version.text}</strong>
            </li>
          ))}
        </ol>
        <p className="knowledge-record-note">
          {versions.length > 1
            ? 'Every version is kept. Nothing is overwritten.'
            : 'No earlier version exists.'}
        </p>
      </>
    ),
  };
}

function actionView(lineage: KnowledgeOutcomeLineage, zone: string | undefined): RecordView {
  return {
    title: 'Action record',
    link: null,
    body: (
      <>
        <strong className="knowledge-record-lead">{lineage.action.label}</strong>
        <Facts
          facts={[
            { label: 'Status', value: humanize(lineage.action.status) },
            { label: 'Run', value: lineage.observation.execution.label },
            { label: 'When', value: shortDate(lineage.observation.occurred_at, zone) },
          ]}
        />
        <p className="knowledge-record-note">The record of what was done with this fact.</p>
      </>
    ),
  };
}

function outcomeView(lineage: KnowledgeOutcomeLineage, zone: string | undefined): RecordView {
  return {
    title: 'Outcome record',
    link: lineage.owner_action
      ? { href: lineage.owner_action.href, label: lineage.owner_action.action_label }
      : null,
    body: (
      <>
        <strong className="knowledge-record-lead">{lineage.outcome_claim.text}</strong>
        <Facts
          facts={[
            { label: 'Result', value: humanize(lineage.action.status) },
            { label: 'Recorded', value: shortDate(lineage.outcome_claim.occurred_at, zone) },
          ]}
        />
        {lineage.evidence.length ? <EvidenceList evidence={lineage.evidence} /> : null}
      </>
    ),
  };
}

/** The record a chain step points at, or null when the claim no longer carries it. */
export function resolveRecord(
  record: KnowledgeRecordRef,
  context: KnowledgeRecordContext,
  zone: string | undefined
): RecordView | null {
  const { claim, interaction, outcomeLineage } = context;
  if (record.kind === 'fact') return factView(claim, zone);
  if (record.kind === 'evidence') {
    if (interaction && record.index === 0) return interactionView(claim, interaction, zone);
    const item = claim.evidence[record.index];
    return item ? evidenceView(item, zone) : null;
  }
  const lineage = outcomeLineage.find(entry => entry.relationship_id === record.relationshipId);
  if (!lineage) return null;
  return record.kind === 'action' ? actionView(lineage, zone) : outcomeView(lineage, zone);
}

export function KnowledgeRecordDrawer({
  record,
  context,
  onClose,
}: {
  record: KnowledgeRecordRef;
  context: KnowledgeRecordContext;
  onClose: () => void;
}) {
  const zone = useDisplayTimeZone();
  const view = resolveRecord(record, context, zone);
  if (!view) return null;
  return (
    <Drawer
      title={view.title}
      width={RECORD_DRAWER_WIDTH}
      open
      onClose={onClose}
      contentStyle={{ padding: 0 }}
      header={
        <div className="knowledge-record-header">
          <h2>{view.title}</h2>
          <Button
            layout="unstyled"
            className="knowledge-record-close rb-focus-ring"
            aria-label="Close record"
            onClick={onClose}
          >
            <DcIcon name="x" size={16} />
          </Button>
        </div>
      }
      footer={
        <div className="knowledge-record-footer">
          {view.link ? (
            <Button
              label={view.link.label}
              variant="ghost"
              size="sm"
              icon="arrow"
              onClick={() => window.location.assign(view.link!.href)}
            />
          ) : null}
          <Button label="Done" variant="secondary" size="sm" icon="none" onClick={onClose} />
        </div>
      }
    >
      <div className="knowledge-record-body">{view.body}</div>
    </Drawer>
  );
}
