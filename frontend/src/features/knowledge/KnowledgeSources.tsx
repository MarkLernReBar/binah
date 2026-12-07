import { type KnowledgeSource } from '@/data/organizationKnowledge';
import { Banner, Button, Card, DcIcon, EmptyState, Pill } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import {
  ageLabel,
  declaresOutcomeAggregate,
  humanize,
  outcomeHealthGroups,
  shortDate,
  zonedHeader,
} from './knowledgeFormat';

const RECOVERY_POLLING_STATUSES = new Set(['queued', 'running', 'retrying']);

export type RecoveryFeedback =
  | { kind: 'attempt'; sourceKey: string; sourceLabel: string; status: string }
  | { kind: 'error'; sourceKey: string; message: string };

export function SourcesPanel({
  sources,
  canOpenOwner,
  onOpenOwner,
  onRecover,
  recoveringSourceKey,
  recoveryFeedback,
}: {
  sources: KnowledgeSource[];
  canOpenOwner: (source: KnowledgeSource) => boolean;
  onOpenOwner: (source: KnowledgeSource) => void;
  onRecover: (source: KnowledgeSource) => void;
  recoveringSourceKey?: string;
  recoveryFeedback?: RecoveryFeedback;
}) {
  const zone = useDisplayTimeZone();
  const recoverySource = recoveryFeedback
    ? sources.find(source => source.key === recoveryFeedback.sourceKey)
    : undefined;
  const latestAttempt = recoverySource?.operational_health?.latest_attempt;
  const recoveryStatus =
    recoveryFeedback?.kind === 'attempt'
      ? (latestAttempt?.status ?? recoveryFeedback.status)
      : undefined;
  const recoveryTone =
    recoveryFeedback?.kind === 'error' ||
    recoveryStatus === 'failed' ||
    recoveryStatus === 'cancelled'
      ? 'danger'
      : 'success';
  const recoveryMessage =
    recoveryFeedback?.kind === 'error'
      ? recoveryFeedback.message
      : recoveryFeedback && recoveryStatus
        ? (latestAttempt?.result_message ??
          (RECOVERY_POLLING_STATUSES.has(recoveryStatus)
            ? `${recoverySource?.label ?? recoveryFeedback.sourceLabel} recovery is ${humanize(recoveryStatus).toLowerCase()}. The source status will update when the provider finishes.`
            : `${recoverySource?.label ?? recoveryFeedback.sourceLabel} recovery ${humanize(recoveryStatus).toLowerCase()}.`))
        : '';
  const healthGroups = outcomeHealthGroups(sources);
  return (
    <div className="knowledge-sources">
      <div className="knowledge-card-heading">
        <div>
          <p className="knowledge-overline">Evidence network</p>
          <h2>Source health</h2>
          <p className="knowledge-muted">
            Sources remain authoritative. Organizational Knowledge keeps cited, versioned knowledge.
          </p>
        </div>
      </div>
      {recoveryFeedback ? (
        <div role={recoveryTone === 'danger' ? 'alert' : 'status'}>
          <Banner
            tone={recoveryTone}
            title={
              recoveryStatus ? `Recovery ${humanize(recoveryStatus)}` : 'Recovery did not start'
            }
            message={recoveryMessage}
            dismissible={false}
          >
            {recoveryTone === 'danger' && recoverySource ? (
              <Button
                label="Try recovery again"
                variant="secondary"
                size="sm"
                icon="refresh"
                onClick={() => onRecover(recoverySource)}
              />
            ) : null}
          </Banner>
        </div>
      ) : null}
      {sources.length ? (
        <div className="knowledge-source-table" role="table" aria-label="Knowledge sources">
          <div className="knowledge-source-row knowledge-source-header" role="row">
            <span role="columnheader">Source</span>
            <span role="columnheader">Evidence</span>
            <span role="columnheader">Claims</span>
            <span role="columnheader">Review backlog</span>
            <span role="columnheader">{zonedHeader('Last success', zone)}</span>
            <span role="columnheader">Status</span>
          </div>
          {sources.map(source => (
            <div className="knowledge-source-row" role="row" key={source.key}>
              <span role="cell" className="knowledge-source-name">
                <span className="knowledge-source-icon" aria-hidden="true">
                  <DcIcon name="database" size={17} />
                </span>
                <span>
                  <strong>{source.label}</strong>
                  <small>
                    {source.kind_label} ·{' '}
                    {`${source.object_count.toLocaleString()} ${
                      source.object_count === 1 ? 'artifact' : 'artifacts'
                    }`}
                  </small>
                  {source.owner_action && canOpenOwner(source) ? (
                    <Button
                      label={source.owner_action.label}
                      variant="ghost"
                      size="sm"
                      icon="arrow"
                      onClick={() => onOpenOwner(source)}
                    />
                  ) : null}
                </span>
              </span>
              <span role="cell">{(source.evidence_count ?? 0).toLocaleString()}</span>
              <span role="cell">{source.claim_count.toLocaleString()}</span>
              <span role="cell">
                {(source.review_backlog_count ?? source.backlog_count ?? 0).toLocaleString()}
              </span>
              <span role="cell">
                {ageLabel(source.last_success ?? source.last_seen, zone, { withZoneName: false })}
              </span>
              <span role="cell">
                <Pill
                  label={humanize(source.status)}
                  tone={
                    source.status === 'attention'
                      ? 'danger'
                      : source.status === 'review' || source.status === 'stale'
                        ? 'warning'
                        : source.status === 'active'
                          ? 'success'
                          : 'neutral'
                  }
                />
                {source.operational_health ? (
                  <>
                    {source.operational_health.status !== 'healthy' ||
                    source.operational_health.backlog_count > 0 ? (
                      <small>
                        {source.operational_health.status === 'attention'
                          ? 'Last run failed'
                          : source.operational_health.backlog_count > 0
                            ? `${source.operational_health.backlog_count.toLocaleString()} awaiting a run`
                            : 'Catching up'}
                      </small>
                    ) : null}
                    {source.operational_health.latest_attempt ? (
                      <small>
                        Recovery {humanize(source.operational_health.latest_attempt.status)} ·{' '}
                        {shortDate(source.operational_health.latest_attempt.created_at, zone)}
                      </small>
                    ) : null}
                    {source.operational_health.recovery?.available ? (
                      <Button
                        label={source.operational_health.recovery.label}
                        variant="secondary"
                        size="sm"
                        icon="refresh"
                        status={recoveringSourceKey === source.key ? 'loading' : 'idle'}
                        disabled={recoveringSourceKey === source.key}
                        onClick={() => onRecover(source)}
                      />
                    ) : null}
                  </>
                ) : null}
              </span>
            </div>
          ))}
        </div>
      ) : (
        <Card>
          <EmptyState
            glyph="integrations"
            title="No authorized evidence sources"
            body="A registered source owner will appear here when it has authorized evidence to show."
          />
        </Card>
      )}
      {sources.some(declaresOutcomeAggregate) ? (
        <section className="knowledge-outcome-health" aria-labelledby="integration-health-title">
          <div className="knowledge-card-heading">
            <div>
              <h2 id="integration-health-title">Integration health</h2>
              <p className="knowledge-muted">
                Runs from connected systems are kept as evidence. Counts per operation; every
                individual run stays in the source system.
              </p>
            </div>
          </div>
          {healthGroups.length ? (
            <div className="knowledge-source-table" role="table" aria-label="Integration health">
              <div
                className="knowledge-source-row knowledge-outcome-row knowledge-source-header"
                role="row"
              >
                <span role="columnheader">Operation</span>
                <span role="columnheader">Results</span>
                <span role="columnheader">{zonedHeader('Last success', zone)}</span>
                <span role="columnheader">{zonedHeader('Last failure', zone)}</span>
              </div>
              {healthGroups.map(group => (
                <div
                  className="knowledge-source-row knowledge-outcome-row"
                  role="row"
                  key={group.key}
                >
                  <span role="cell">
                    <strong>{group.label}</strong>
                  </span>
                  <span role="cell">
                    {group.results
                      .map(result => `${result.count.toLocaleString()} ${result.label}`)
                      .join(' · ')}
                  </span>
                  <span role="cell">
                    {group.lastSuccess
                      ? shortDate(group.lastSuccess, zone, { withZoneName: false })
                      : 'Not recorded'}
                  </span>
                  <span role="cell">
                    {group.lastFailure
                      ? shortDate(group.lastFailure, zone, { withZoneName: false })
                      : 'Not recorded'}
                  </span>
                </div>
              ))}
            </div>
          ) : (
            <p className="knowledge-muted" role="status">
              No runs from connected systems have been recorded yet.
            </p>
          )}
        </section>
      ) : null}
    </div>
  );
}
