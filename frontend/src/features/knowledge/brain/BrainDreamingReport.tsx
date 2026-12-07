import { useQuery } from '@tanstack/react-query';

import { Button } from '@/design-system';
import { calendarDayLabel } from '@/lib/time/formatInstant';

import { fetchBrainDreamingReport } from './brainAdapter';
import type {
  BrainDreamingBrain,
  BrainDreamingChange,
  BrainDreamingObservation,
  BrainDreamingReport,
} from './brainContracts';
import {
  plainClaimText,
  plainProposalTitle,
} from './plainBrainText';

const DREAMING_SURFACE_LABELS: Record<string, string> = {
  brain_links: 'the Brain’s links',
  brain_edits: 'Brain edits',
  brain_review: 'Brain review',
};

function plainSurfaceLabel(surface: string): string {
  return DREAMING_SURFACE_LABELS[surface] ?? surface.replaceAll('_', ' ');
}

const ACTION_LABELS: Record<string, string> = {
  created: 'New proposal',
  extended: 'Extended an open proposal',
  unchanged: 'Already proposed; nothing new',
  skipped_dismissed: 'Skipped: an admin dismissed this pattern',
  recorded_suppressed: 'Recorded, not proposed',
};

function actionLabel(action: string): string {
  return ACTION_LABELS[action] ?? action.replaceAll('_', ' ');
}

const KIND_ORDER = ['conflict', 'stale', 'link', 'phrasing'] as const;

const KIND_HEADINGS: Record<string, string> = {
  conflict: 'Statements that disagree',
  stale: 'Possibly out of date',
  link: 'Pages linked together',
  phrasing: 'Other ways of asking added',
};

const DECISION_LABELS: Record<string, string> = {
  waiting: 'Waiting for your review',
  already_waiting: 'Waiting for your review',
  accepted: 'Accepted',
  dismissed: 'Dismissed',
  unchanged: 'Nothing new to add',
  skipped_dismissed: 'Skipped: you dismissed this before',
  held_back: 'Held back: the review queue is full',
};

function decisionLabel(decision: string): string {
  return DECISION_LABELS[decision] ?? decision.replaceAll('_', ' ');
}

function pageHref(pageId: string): string {
  return `/knowledge?page=${encodeURIComponent(`brain:${pageId}`)}`;
}

function plural(count: number, one: string, many = `${one}s`): string {
  return `${count} ${count === 1 ? one : many}`;
}

function summaryLine(brain: BrainDreamingBrain, changes: BrainDreamingChange[]): string {
  const waiting = new Set(
    changes.filter(c => c.decision === 'waiting').map(c => c.pages[0]?.slug)
  ).size;
  const parts = [
    `Last night the Brain held ${plural(brain.before.pages, 'page')} and ${plural(brain.before.links, 'link')}.`,
    brain.found.unlinked_pages
      ? `${plural(brain.found.unlinked_pages, 'page')} had no link to or from any other page.`
      : 'Every page could be reached from another.',
    brain.found.conflicts
      ? `${plural(brain.found.conflicts, 'statement')} gave a figure that disagrees with another.`
      : null,
    brain.found.stale ? `${plural(brain.found.stale, 'fact')} may be out of date.` : null,
    waiting
      ? `${plural(waiting, 'change')} wait${waiting === 1 ? 's' : ''} for your review below. Nothing changes what Binah reads until you accept it.`
      : 'Nothing is waiting for your review.',
  ];
  return parts.filter(Boolean).join(' ');
}

function Change({ change }: { change: BrainDreamingChange }) {
  return (
    <li className="brain-dream-change">
      <p className="rb-type-body-sm brain-dream-statement">{change.why}</p>
      <p className="brain-meta rb-type-meta">
        {change.pages.map((page, index) => (
          <span key={`${page.slug}:${index}`}>
            {index ? ' · ' : ''}
            {page.page_id ? <a href={pageHref(page.page_id)}>{page.title}</a> : page.title}
          </span>
        ))}
        {' — '}
        <span className="brain-dream-decision" data-decision={change.decision}>
          {decisionLabel(change.decision)}
        </span>
      </p>
    </li>
  );
}

function deduplicateChanges(changes: BrainDreamingChange[]): BrainDreamingChange[] {
  const seenConflicts = new Set<string>();
  return changes.filter(change => {
    if (change.kind !== 'conflict' || change.pages.length < 2) return true;
    const key = change.pages
      .map(page => page.slug)
      .sort()
      .join('|');
    if (seenConflicts.has(key)) return false;
    seenConflicts.add(key);
    return true;
  });
}

function ChangesSection({ report }: { report: BrainDreamingReport }) {
  const { brain } = report;
  const changes = deduplicateChanges(report.changes);
  if (!changes.length && !brain) return null;
  return (
    <section className="brain-dream-changes" aria-label="What changed and why">
      <h4 className="rb-type-body-sm brain-dream-subhead">What changed and why</h4>
      {brain ? <p className="rb-type-body-sm">{summaryLine(brain, changes)}</p> : null}
      {brain?.phrasing.status === 'unavailable' || brain?.phrasing.status === 'held_back' ? (
        <p className="rb-type-body-sm brain-muted">
          {brain.phrasing.status === 'held_back'
            ? 'No new ways of asking were added: '
            : 'Other ways of asking could not be added: '}
          {brain.phrasing.reason}.
        </p>
      ) : null}
      {KIND_ORDER.map(kind => {
        const group = changes.filter(change => change.kind === kind);
        if (!group.length) return null;
        return (
          <details key={kind} className="brain-dream-group" open={kind !== 'phrasing' && kind !== 'link'}>
            <summary className="rb-type-body-sm">
              {KIND_HEADINGS[kind]} ({group.length})
            </summary>
            <ul className="brain-dream-list">
              {group.map((change, index) => (
                <Change key={`${kind}:${change.pages[0]?.slug}:${index}`} change={change} />
              ))}
            </ul>
          </details>
        );
      })}
    </section>
  );
}

function nightLabel(night: string | null): string {
  if (!night) return 'No night recorded yet';
  return calendarDayLabel(night) || night;
}

function Observation({ observation }: { observation: BrainDreamingObservation }) {
  return (
    <li className="brain-dream-observation">
      <p className="rb-type-body-sm brain-dream-statement">{observation.statement}</p>
      <p className="brain-meta rb-type-meta">
        {actionLabel(observation.action)} · {plainSurfaceLabel(observation.surface)} ·{' '}
        {`${observation.source_read_ids.length} ${
          observation.source_read_ids.length === 1 ? 'source' : 'sources'
        }`}
      </p>
      {observation.suppression_reasons.length ? (
        <p className="brain-meta rb-type-meta">
          Held back: {observation.suppression_reasons.join('; ')}
        </p>
      ) : null}
    </li>
  );
}

function ReportBody({ report }: { report: BrainDreamingReport }) {
  if (report.status === 'disabled') {
    return (
      <p className="rb-type-body-sm brain-muted">
        Dreaming is turned off for this organization. Nothing runs overnight, and nothing here is
        invented.
      </p>
    );
  }
  if (report.status === 'not_run') {
    return (
      <p className="rb-type-body-sm brain-muted">
        {report.checked_nights.length
          ? `No dreaming night has run in the last ${report.checked_nights.length} days.`
          : 'No dreaming night has run yet.'}{' '}
        When one does, what changed and why appears here.
      </p>
    );
  }
  return (
    <>
      <ChangesSection report={report} />
      {report.observations.length ? (
        <>
          <h4 className="rb-type-body-sm brain-dream-subhead">What it noticed</h4>
          <ul className="brain-dream-list">
            {report.observations.map(observation => (
              <Observation key={observation.observation_id} observation={observation} />
            ))}
          </ul>
        </>
      ) : (
        <p className="rb-type-body-sm brain-muted">
          Dreaming ran and found nothing new to propose.
        </p>
      )}
      {report.proposals.length ? (
        <>
          <h4 className="rb-type-body-sm brain-dream-subhead">Proposals it touched</h4>
          <ul className="brain-dream-list">
            {report.proposals.map(proposal => {
              const filteredClaims = proposal.claims.filter(
                claim =>
                  !claim.source_ref.startsWith('brain_page_unlinked:integration-outcome-') &&
                  !claim.text.includes('integration-outcome-')
              );
              const renderClaim = (claim: (typeof filteredClaims)[number]) => (
                <li key={`${proposal.slug}:${claim.source_ref}:${claim.text}`}>
                  <span className="rb-type-body-sm">{plainClaimText(claim.text)}</span>
                  <span className="brain-meta rb-type-meta">
                    {' '}
                    · {claim.status} · source {claim.source_ref}
                  </span>
                </li>
              );
              return (
                <li key={proposal.slug} className="brain-dream-proposal">
                  <p className="rb-type-body-sm">
                    {plainProposalTitle(proposal.title)}{' '}
                    <span className="brain-meta rb-type-meta">({proposal.status})</span>
                  </p>
                  <ul className="brain-dream-claims">
                    {(filteredClaims.length > 3
                      ? filteredClaims.slice(0, 3)
                      : filteredClaims
                    ).map(renderClaim)}
                  </ul>
                  {filteredClaims.length > 3 ? (
                    <details className="brain-dream-group">
                      <summary className="rb-type-meta">
                        Show {filteredClaims.length - 3} more claims
                      </summary>
                      <ul className="brain-dream-claims">
                        {filteredClaims.slice(3).map(renderClaim)}
                      </ul>
                    </details>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </>
      ) : null}
    </>
  );
}

export function BrainDreamingSection() {
  const report = useQuery({
    queryKey: ['brain-dreaming-report'],
    queryFn: fetchBrainDreamingReport,
    retry: false,
  });

  return (
    <section className="brain-dreaming" aria-labelledby="brain-dreaming-title">
      <div className="brain-dreaming-head">
        <div>
          <h3 id="brain-dreaming-title" className="rb-type-title-sm">
            What changed overnight
          </h3>
          <p className="rb-type-body-sm brain-muted">
            The Brain files what the platform noticed while you were away. Every change waits for a
            person before it counts as knowledge.
          </p>
        </div>
        <p className="brain-dreaming-night rb-type-body-sm">
          {report.isSuccess ? nightLabel(report.data.night) : 'Dreaming report'}
        </p>
      </div>
      {report.isPending ? (
        <p className="rb-type-body-sm brain-muted" role="status">
          Reading the last night…
        </p>
      ) : report.isError ? (
        <div className="brain-dreaming-error" role="alert">
          <p className="rb-type-body-sm">
            The dreaming report could not be read. Try again.
          </p>
          <Button
            label="Try again"
            variant="ghost"
            size="sm"
            onClick={() => void report.refetch()}
          />
        </div>
      ) : (
        <ReportBody report={report.data} />
      )}
    </section>
  );
}
