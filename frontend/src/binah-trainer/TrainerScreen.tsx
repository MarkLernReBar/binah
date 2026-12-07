/**
 * The AI Trainer screen: calibration (pair comparison, apply, recenter, review)
 * plus the two read-only operator views the source tree shipped.
 *
 * PORTED BEHAVIOUR
 * ``Training runs`` and ``Preference history`` are the source's
 * ``features/trainer/TrainerPage.tsx`` panels, with the same copy, the same
 * loading / error / empty states, the same working retry, and the same weight
 * bars with signed deltas.
 *
 * WHAT HAS NO UPSTREAM ENTRYPOINT
 * The source's screen was read-only: recenter runs and the audit trail, nothing
 * else. Pair comparison, apply, re-center and review existed as HTTP routes with
 * no UI anywhere in the source frontend. The ``Calibration`` panel here is
 * therefore NEW UI over an already-shipped API, and it is the reason a session
 * list route had to be added to the backend (see ``trainer/urls.py``). Every
 * state it renders — not approved, prescreen pending, no pairs, already applied —
 * is the backend's own refusal reason, shown verbatim rather than smoothed into a
 * generic failure.
 */

import { useState, type CSSProperties, type ReactNode } from 'react';
import { Button, DcIcon, Pill } from '@/design-system';

import {
  formatTrainerTimestamp,
  mapChoiceLabel,
  mapTrainerCapabilities,
  mapTrainerJudge,
  type TrainerAuditEventView,
  type TrainerLabelView,
  type TrainerRunView,
  type TrainerSessionDetailView,
} from './adapters';
import { TrainerAdminPanel } from './adminWorkflow';
import { trainerRefusalReason } from './api';
import { useDisplayTimeZone } from './displayZone';
import {
  useApplyTrainerSession,
  usePickTrainerComparison,
  useRecenterTrainerSession,
  useReviewTrainerSession,
  useTrainerAuditTrail,
  useTrainerRecenterRuns,
  useTrainerSessionDetail,
  useTrainerSessions,
} from './useTrainer';

/** Which wire side a screen side maps to. A swapped pair flips the mapping. */
export function wireChoiceForScreenSide(
  side: 'a' | 'b',
  swapped: boolean
): 'a' | 'b' {
  if (!swapped) return side;
  return side === 'a' ? 'b' : 'a';
}

export function TrainerScreen() {
  const sessionsQuery = useTrainerSessions();
  const runsQuery = useTrainerRecenterRuns();
  const auditQuery = useTrainerAuditTrail();
  const [selectedSessionId, setSelectedSessionId] = useState<string | null>(null);

  const sessionsOverview = sessionsQuery.data;
  const sessions = sessionsOverview?.rows ?? [];
  // The server decides who may author; the screen only renders what it is told.
  // An unreadable list is a member-looking screen, never an authoring one.
  const capabilities = sessionsOverview?.capabilities ?? mapTrainerCapabilities(undefined);
  const judge = sessionsOverview?.judge ?? mapTrainerJudge(undefined);
  const runs = runsQuery.data ?? [];
  const events = auditQuery.data ?? [];
  const awaitingReview = runs.filter(run => run.review?.label === 'Pending admin review').length;

  // The first session is selected implicitly so the panel is useful on load
  // without a click; an explicit selection wins once the operator makes one.
  const activeSessionId = selectedSessionId ?? sessions[0]?.key ?? null;

  return (
    <section style={frameStyle} data-screen-label="AI Trainer">
      <header style={headerStyle}>
        <div>
          <h1 style={pageTitleStyle}>AI Trainer</h1>
          <p style={pageSubStyle}>
            Compare alternatives, review the preferences your team teaches Binah, and inspect past training runs.
          </p>
        </div>
      </header>

      <div style={tileRowStyle}>
        <MetricTile
          label="Training runs"
          value={runsQuery.isSuccess ? String(runs.length) : '—'}
          tone="accent"
          note="Most recent shown first"
        />
        <MetricTile
          label="Awaiting admin review"
          value={runsQuery.isSuccess ? String(awaitingReview) : '—'}
          tone={awaitingReview > 0 ? 'warning' : 'success'}
          note={awaitingReview > 0 ? 'Needs a decision' : 'Nothing waiting'}
        />
        <MetricTile
          label="Preference changes"
          value={auditQuery.isSuccess ? String(events.length) : '—'}
          tone="accent"
          note="Recorded as they were applied"
        />
      </div>

      <TrainerAdminPanel
        capabilities={capabilities}
        judge={judge}
        sessionId={activeSessionId}
        onSessionCreated={setSelectedSessionId}
      />

      <CalibrationPanel
        sessions={sessions}
        sessionsLoading={sessionsQuery.isLoading}
        sessionsError={sessionsQuery.isError}
        onRetrySessions={() => void sessionsQuery.refetch()}
        activeSessionId={activeSessionId}
        onSelectSession={setSelectedSessionId}
      />

      <div style={columnsStyle}>
        <TrainingRunsPanel
          runs={runs}
          isLoading={runsQuery.isLoading}
          isError={runsQuery.isError}
          isSuccess={runsQuery.isSuccess}
          awaitingReview={awaitingReview}
          onRetry={() => void runsQuery.refetch()}
        />
        <PreferenceHistoryPanel
          events={events}
          isLoading={auditQuery.isLoading}
          isError={auditQuery.isError}
          isSuccess={auditQuery.isSuccess}
          onRetry={() => void auditQuery.refetch()}
        />
      </div>
    </section>
  );
}

export default TrainerScreen;

/* --------------------------------------------------------------- tiles */

/**
 * The design system barrel in this build does not export ``MetricTile`` (the
 * source imported it from the full library), and the barrel is owned elsewhere.
 * This is the same tile: label, big value, tone-coloured accent, one note line.
 */
function MetricTile({
  label,
  value,
  tone,
  note,
}: {
  label: string;
  value: string;
  tone: 'accent' | 'success' | 'warning';
  note: string;
}) {
  const accent =
    tone === 'success'
      ? 'var(--rb-success-text)'
      : tone === 'warning'
        ? 'var(--rb-warning-text)'
        : 'var(--rb-teal-text)';
  return (
    <div style={tileStyle}>
      <span style={tileLabelStyle}>{label}</span>
      <strong style={{ ...tileValueStyle, color: accent }}>{value}</strong>
      <span style={mutedStyle}>{note}</span>
    </div>
  );
}

/* -------------------------------------------------------- calibration */

function CalibrationPanel({
  sessions,
  sessionsLoading,
  sessionsError,
  onRetrySessions,
  activeSessionId,
  onSelectSession,
}: {
  sessions: {
    key: string;
    profileName: string;
    status: TrainerLabelView;
    comparisonsPending: number;
    comparisonsPassed: number;
    prescreenTarget: number;
  }[];
  sessionsLoading: boolean;
  sessionsError: boolean;
  onRetrySessions: () => void;
  activeSessionId: string | null;
  onSelectSession: (sessionId: string) => void;
}) {
  return (
    <section style={panelStyle} aria-label="Calibration">
      <div style={panelHeaderStyle}>
        <h2 style={panelTitleStyle}>Calibration</h2>
        <p style={mutedStyle}>
          Each session compares two generated candidates. Pick the one that sounds right for the
          account; when the last pair is decided the winning weighting is applied to the profile
          and waits for an admin to accept or reject it.
        </p>
      </div>
      {sessionsLoading ? (
        <div role="status" style={stateBoxStyle}>
          Loading calibration sessions…
        </div>
      ) : null}
      {sessionsError ? (
        <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
          <span style={{ flex: 1 }}>Calibration sessions could not be loaded.</span>
          <Button label="Try again" variant="secondary" size="sm" onClick={onRetrySessions} />
        </div>
      ) : null}
      {!sessionsLoading && !sessionsError && sessions.length === 0 ? (
        <div style={stateBoxStyle}>
          No calibration sessions assigned to you yet. One appears as soon as a trainer session is
          generated and pre-screened.
        </div>
      ) : null}
      {sessions.length > 0 ? (
        <ul style={sessionListStyle} aria-label="Your calibration sessions">
          {sessions.map(session => (
            <li key={session.key}>
              <button
                type="button"
                onClick={() => onSelectSession(session.key)}
                aria-pressed={session.key === activeSessionId}
                style={{
                  ...sessionButtonStyle,
                  borderColor:
                    session.key === activeSessionId
                      ? 'var(--rb-teal)'
                      : 'var(--rb-border-soft)',
                }}
              >
                <span style={sessionNameStyle}>{session.profileName}</span>
                <Pill label={session.status.label} tone={session.status.tone} size="sm" dot />
                <span style={mutedStyle}>
                  {session.comparisonsPending} waiting · {session.comparisonsPassed}/
                  {session.prescreenTarget} pre-screen passed
                </span>
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {activeSessionId ? <SessionDetail sessionId={activeSessionId} /> : null}
    </section>
  );
}

function SessionDetail({ sessionId }: { sessionId: string }) {
  const detailQuery = useTrainerSessionDetail(sessionId);

  if (detailQuery.isLoading) {
    return (
      <div role="status" style={stateBoxStyle}>
        Loading session…
      </div>
    );
  }
  if (detailQuery.isError || !detailQuery.data) {
    return (
      <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
        <span style={{ flex: 1 }}>This session could not be loaded.</span>
        <Button
          label="Try again"
          variant="secondary"
          size="sm"
          onClick={() => void detailQuery.refetch()}
        />
      </div>
    );
  }
  return <SessionDetailBody sessionId={sessionId} detail={detailQuery.data} />;
}

function SessionDetailBody({
  sessionId,
  detail,
}: {
  sessionId: string;
  detail: TrainerSessionDetailView;
}) {
  const pick = usePickTrainerComparison(sessionId);
  const apply = useApplyTrainerSession(sessionId);
  const recenter = useRecenterTrainerSession(sessionId);
  const review = useReviewTrainerSession(sessionId);
  const [editText, setEditText] = useState('');

  const comparison = detail.nextComparison;
  const outcome = pick.data?.apply ?? null;
  const applyRefusal = trainerRefusalReason(apply.error);
  // A structured refusal names the reason; anything else falls back to the
  // client's own message, which already carries the HTTP status.
  const refusal =
    (pick.error ? trainerRefusalReason(pick.error) ?? pick.error.message : null) ??
    (recenter.error
      ? trainerRefusalReason(recenter.error) ?? recenter.error.message
      : null) ??
    (review.error ? trainerRefusalReason(review.error) ?? review.error.message : null) ??
    (apply.error && !applyRefusal ? apply.error.message : null);

  const decide = (screenSide: 'a' | 'b' | 'neither') => {
    if (!comparison) return;
    const choice =
      screenSide === 'neither'
        ? ('neither' as const)
        : wireChoiceForScreenSide(screenSide, comparison.swapped);
    pick.mutate({
      comparisonId: comparison.key,
      body: { choice, edit_text: editText.trim() },
    });
    setEditText('');
  };

  return (
    <div style={detailStyle}>
      <div style={detailHeadStyle}>
        <strong style={detailNameStyle}>{detail.profileName}</strong>
        <Pill label={detail.status.label} tone={detail.status.tone} size="sm" dot />
        <Pill label={detail.purpose.label} tone={detail.purpose.tone} size="sm" />
        <Pill
          label={detail.operatorApproved ? 'Approved for review' : 'Awaiting operator approval'}
          tone={detail.operatorApproved ? 'success' : 'warning'}
          size="sm"
        />
      </div>

      <div style={metaRowStyle}>
        <span style={mutedStyle}>
          {detail.comparisonsCompleted} of {detail.comparisonsTotal} pairs decided · prescreen
          passed {detail.prescreen.passed}/{detail.prescreen.target}
        </span>
        {detail.prescreen.operatorApproved ? null : (
          <span style={{ ...mutedStyle, color: 'var(--rb-warning-text)' }}>
            An operator must approve this session before any pair can be decided.
          </span>
        )}
      </div>

      {comparison ? (
        <div style={pairStyle} aria-label="Next pair">
          <p style={pairPromptStyle}>Which one would you send to this account?</p>
          <div style={pairGridStyle}>
            <CandidateCard
              side="a"
              title="Candidate A"
              candidate={comparison.left}
              onChoose={() => decide('a')}
              disabled={pick.isPending}
            />
            <CandidateCard
              side="b"
              title="Candidate B"
              candidate={comparison.right}
              onChoose={() => decide('b')}
              disabled={pick.isPending}
            />
          </div>
          {comparison.swapped ? (
            <p style={mutedStyle}>
              Shown reversed: the left card is the second candidate on file. Your choice is
              recorded against the candidate you actually see.
            </p>
          ) : null}
          <label style={fieldLabelStyle} htmlFor="trainer-edit-text">
            Optional: describe what you would change
          </label>
          <textarea
            id="trainer-edit-text"
            value={editText}
            onChange={event => setEditText(event.target.value)}
            rows={2}
            style={textareaStyle}
            placeholder="e.g. shorter, drop the exclamation marks"
          />
          <div style={actionRowStyle}>
            <Button
              label="Choose A"
              variant="primary"
              size="sm"
              onClick={() => decide('a')}
              status={pick.isPending ? 'loading' : 'idle'}
            />
            <Button label="Choose B" variant="secondary" size="sm" onClick={() => decide('b')} />
            <Button
              label="Neither"
              variant="ghost"
              size="sm"
              onClick={() => decide('neither')}
            />
            <span style={mutedStyle}>
              <Pill label={comparison.prescreen.label} tone={comparison.prescreen.tone} size="sm" />
            </span>
          </div>
        </div>
      ) : (
        <div style={stateBoxStyle}>
          {detail.comparisonsPending > 0
            ? 'The remaining pairs have not cleared pre-screen yet, so none can be decided.'
            : 'Every pair in this session is decided.'}
        </div>
      )}

      {pick.data ? (
        <StageNote
          headline={
            pick.data.ingestion.ingested
              ? 'Decision recorded and fed into preference learning.'
              : `Decision recorded. Learning skipped: ${pick.data.ingestion.reason ?? 'unknown reason'}.`
          }
          detail={
            outcome
              ? outcome.applied
                ? `Applied "${outcome.winning_variant_key ?? 'winning variant'}" to the profile — pending admin review.`
                : `Not applied yet: ${outcome.reason ?? 'unknown reason'}.`
              : `${pick.data.comparisons_pending} pair(s) left in this session.`
          }
          tone={outcome?.applied === false ? 'warning' : 'success'}
        />
      ) : null}

      <div style={actionRowStyle}>
        <Button
          label="Apply learned weights"
          variant="secondary"
          size="sm"
          onClick={() => apply.mutate()}
          status={apply.isPending ? 'loading' : 'idle'}
        />
        <Button
          label="Start re-centering"
          variant="secondary"
          size="sm"
          onClick={() => recenter.mutate()}
          status={recenter.isPending ? 'loading' : 'idle'}
        />
        <Button
          label="Accept applied weights"
          variant="primary"
          size="sm"
          onClick={() => review.mutate({ decision: 'accepted' })}
          status={review.isPending ? 'loading' : 'idle'}
        />
        <Button
          label="Reject applied weights"
          variant="danger"
          size="sm"
          onClick={() => review.mutate({ decision: 'rejected' })}
        />
      </div>

      {applyRefusal ? (
        <StageNote
          headline="The session cannot be applied yet."
          detail={`Reason: ${applyRefusal}.`}
          tone="warning"
        />
      ) : null}
      {apply.data && !apply.data.applied ? (
        <StageNote
          headline="The session cannot be applied yet."
          detail={`Reason: ${apply.data.reason ?? 'unknown reason'}.`}
          tone="warning"
        />
      ) : null}
      {recenter.data && !recenter.data.created ? (
        <StageNote
          headline="Re-centering was refused."
          detail={`Reason: ${recenter.data.reason ?? 'unknown reason'}.`}
          tone="warning"
        />
      ) : null}
      {recenter.data?.created ? (
        <StageNote
          headline="Re-centering session created."
          detail={`Baseline carries the applied weights; the new session is ${
            recenter.data.recenter_session_id ?? 'available'
          }.`}
          tone="success"
        />
      ) : null}
      {review.data?.recorded ? (
        <StageNote
          headline="Review recorded."
          detail={`Status is now ${mapChoiceLabel(review.data.decision ?? null)?.label ?? 'recorded'}.`}
          tone="success"
        />
      ) : null}
      {refusal ? (
        <StageNote
          headline="The action was refused by the server."
          detail={refusal}
          tone="danger"
        />
      ) : null}

      {detail.appliedReview ? <AppliedReviewBlock review={detail.appliedReview} /> : null}
    </div>
  );
}

function CandidateCard({
  side,
  title,
  candidate,
  onChoose,
  disabled,
}: {
  side: 'a' | 'b';
  title: string;
  candidate: { subject: string; body: string; variantLabel: string | null };
  onChoose: () => void;
  disabled: boolean;
}) {
  return (
    <article style={candidateStyle} aria-label={title}>
      <div style={detailHeadStyle}>
        <strong style={detailNameStyle}>{title}</strong>
        {candidate.variantLabel ? (
          <Pill label={candidate.variantLabel} tone="info" size="sm" />
        ) : null}
      </div>
      <p style={candidateSubjectStyle}>{candidate.subject}</p>
      <p style={candidateBodyStyle}>{candidate.body}</p>
      <Button
        label={`Prefer ${side.toUpperCase()}`}
        variant="secondary"
        size="sm"
        onClick={onChoose}
        disabled={disabled}
      />
    </article>
  );
}

function AppliedReviewBlock({ review }: { review: TrainerSessionDetailView['appliedReview'] }) {
  if (!review) return null;
  return (
    <div style={appliedStyle} aria-label="Applied weights">
      <div style={detailHeadStyle}>
        <strong style={detailNameStyle}>Applied weights</strong>
        <Pill label={review.review.label} tone={review.review.tone} size="sm" />
        {review.winningVariantLabel ? (
          <span style={mutedStyle}>Winning variant: {review.winningVariantLabel}</span>
        ) : null}
      </div>
      {review.weights.length > 0 ? (
        <div style={weightListStyle}>
          {review.weights.map(weight => (
            <div key={weight.source} style={weightRowStyle}>
              <span style={weightSourceStyle}>{weight.source}</span>
              <span
                role="progressbar"
                aria-label={`${weight.source} weight ${weight.weightLabel}`}
                aria-valuenow={weight.weightPercent}
                aria-valuemin={0}
                aria-valuemax={100}
                style={weightTrackStyle}
              >
                <span style={{ ...weightBarStyle, width: `${weight.weightPercent}%` }} />
              </span>
              <span style={weightValueStyle}>{weight.weightLabel}</span>
            </div>
          ))}
        </div>
      ) : null}
      {review.winCounts.length > 0 ? (
        <p style={mutedStyle}>
          Wins: {review.winCounts.map(row => `${row.variant} ${row.wins}`).join(' · ')}
        </p>
      ) : null}
    </div>
  );
}

function StageNote({
  headline,
  detail,
  tone,
}: {
  headline: string;
  detail: string;
  tone: 'success' | 'warning' | 'danger';
}) {
  const color =
    tone === 'success'
      ? 'var(--rb-success-text)'
      : tone === 'warning'
        ? 'var(--rb-warning-text)'
        : 'var(--rb-danger-text)';
  return (
    <div role="status" style={{ ...stageNoteStyle, color }}>
      <strong style={stageNoteHeadlineStyle}>{headline}</strong>
      <span style={mutedStyle}>{detail}</span>
    </div>
  );
}

/* ------------------------------------------------------- read-only panels */

function TrainingRunsPanel({
  runs,
  isLoading,
  isError,
  isSuccess,
  awaitingReview,
  onRetry,
}: {
  runs: TrainerRunView[];
  isLoading: boolean;
  isError: boolean;
  isSuccess: boolean;
  awaitingReview: number;
  onRetry: () => void;
}) {
  return (
    <section style={panelStyle} aria-label="Training runs">
      <div style={panelHeaderStyle}>
        <h2 style={panelTitleStyle}>Training runs</h2>
        <p style={mutedStyle}>
          Scheduled runs apply saved preferences on a schedule; manual runs are started by an
          operator.
          {isSuccess && awaitingReview > 0
            ? ` ${awaitingReview} waiting on an admin decision.`
            : ''}
        </p>
      </div>
      <PanelBody
        isLoading={isLoading}
        isError={isError}
        isEmpty={isSuccess && runs.length === 0}
        loadingLabel="Loading training runs…"
        errorLabel="Training runs could not be loaded."
        emptyLabel="No training runs yet. Scheduled and manual runs appear here as soon as one is created."
        onRetry={onRetry}
      >
        {runs.map(run => (
          <RecenterRunRow key={run.key} run={run} />
        ))}
      </PanelBody>
    </section>
  );
}

function PreferenceHistoryPanel({
  events,
  isLoading,
  isError,
  isSuccess,
  onRetry,
}: {
  events: TrainerAuditEventView[];
  isLoading: boolean;
  isError: boolean;
  isSuccess: boolean;
  onRetry: () => void;
}) {
  return (
    <section style={panelStyle} aria-label="Preference history">
      <div style={panelHeaderStyle}>
        <h2 style={panelTitleStyle}>Preference history</h2>
        <p style={mutedStyle}>
          Every preference change the trainer applied, which version won, and how each source was
          weighted.
        </p>
      </div>
      <PanelBody
        isLoading={isLoading}
        isError={isError}
        isEmpty={isSuccess && events.length === 0}
        loadingLabel="Loading preference history…"
        errorLabel="Preference history could not be loaded."
        emptyLabel="No trainer activity recorded yet. Applied preferences and scheduled runs show up here."
        onRetry={onRetry}
      >
        {events.map(event => (
          <AuditEventRow key={event.key} event={event} />
        ))}
      </PanelBody>
    </section>
  );
}

function PanelBody({
  isLoading,
  isError,
  isEmpty,
  loadingLabel,
  errorLabel,
  emptyLabel,
  onRetry,
  children,
}: {
  isLoading: boolean;
  isError: boolean;
  isEmpty: boolean;
  loadingLabel: string;
  errorLabel: string;
  emptyLabel: string;
  onRetry: () => void;
  children: ReactNode;
}) {
  if (isLoading) {
    return (
      <div role="status" style={stateBoxStyle}>
        {loadingLabel}
      </div>
    );
  }
  if (isError) {
    return (
      <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
        <span style={{ flex: 1 }}>{errorLabel}</span>
        <Button label="Try again" variant="secondary" size="sm" onClick={onRetry} />
      </div>
    );
  }
  if (isEmpty) {
    return <div style={stateBoxStyle}>{emptyLabel}</div>;
  }
  return <div>{children}</div>;
}

function RecenterRunRow({ run }: { run: TrainerRunView }) {
  const displayZone = useDisplayTimeZone();
  const createdAt = formatTrainerTimestamp(run.createdAt, displayZone) ?? 'Time unavailable';
  const appliedAt = formatTrainerTimestamp(run.appliedAt, displayZone);
  return (
    <article style={rowStyle} aria-label={`Training run for ${run.profileName}`}>
      <div style={pillRowStyle}>
        <strong style={rowNameStyle}>{run.profileName}</strong>
        <Pill label={run.trigger.label} tone={run.trigger.tone} size="sm" />
        <Pill label={run.status.label} tone={run.status.tone} size="sm" dot />
        {run.review ? <Pill label={run.review.label} tone={run.review.tone} size="sm" /> : null}
      </div>
      <div style={{ ...mutedStyle, marginTop: 'var(--rb-space-sm)' }}>
        Created {createdAt}
        {appliedAt ? ` · Applied ${appliedAt}` : ''}
        {run.isFollowUp ? ' · Follow-up to an earlier training run' : ''}
      </div>
    </article>
  );
}

function AuditEventRow({ event }: { event: TrainerAuditEventView }) {
  const displayZone = useDisplayTimeZone();
  const recordedAt = formatTrainerTimestamp(event.recordedAt, displayZone) ?? 'Time unavailable';
  return (
    <article style={rowStyle} aria-label={`${event.event.label} for ${event.profileName}`}>
      <div style={{ display: 'flex', gap: 'var(--rb-space-sm)', alignItems: 'flex-start' }}>
        <DcIcon
          name="clock"
          size={17}
          style={{ color: 'var(--rb-muted)', marginTop: 'var(--rb-space-3xs)' }}
        />
        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={pillRowStyle}>
            <strong style={rowNameStyle}>{event.profileName}</strong>
            <Pill label={event.event.label} tone={event.event.tone} size="sm" dot />
            {event.review ? (
              <Pill label={event.review.label} tone={event.review.tone} size="sm" />
            ) : null}
          </div>
          <p style={summaryStyle}>{event.summary}</p>
          {event.winningVariantLabel ? (
            <div style={{ ...mutedStyle, marginTop: 'var(--rb-space-xs)' }}>
              Winning variant: <strong>{event.winningVariantLabel}</strong>
            </div>
          ) : null}
          {event.cadenceLabel ? (
            <div style={{ ...mutedStyle, marginTop: 'var(--rb-space-xs)' }}>
              {event.cadenceLabel}
            </div>
          ) : null}
          {event.weights.length > 0 ? (
            <div style={weightListStyle}>
              {event.weights.map(weight => (
                <div key={weight.source} style={weightRowStyle}>
                  <span style={weightSourceStyle}>{weight.source}</span>
                  <span
                    role="progressbar"
                    aria-label={`${weight.source} weight ${weight.weightLabel}`}
                    aria-valuenow={weight.weightPercent}
                    aria-valuemin={0}
                    aria-valuemax={100}
                    style={weightTrackStyle}
                  >
                    <span style={{ ...weightBarStyle, width: `${weight.weightPercent}%` }} />
                  </span>
                  <span style={weightValueStyle}>{weight.weightLabel}</span>
                  {weight.deltaLabel ? (
                    <span
                      style={{
                        ...deltaStyle,
                        color:
                          weight.deltaTone === 'success'
                            ? 'var(--rb-success-text)'
                            : weight.deltaTone === 'danger'
                              ? 'var(--rb-danger-text)'
                              : 'var(--rb-muted)',
                      }}
                    >
                      {weight.deltaLabel}
                    </span>
                  ) : null}
                </div>
              ))}
            </div>
          ) : null}
          <div style={{ ...mutedStyle, marginTop: 'var(--rb-space-sm)' }}>
            Recorded {recordedAt}
          </div>
        </div>
      </div>
    </article>
  );
}

/* ------------------------------------------------------------------ styles */

const frameStyle: CSSProperties = {
  maxWidth: 1120,
  margin: '0 auto',
  padding: 'var(--rb-space-xl) var(--rb-space-lg)',
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-xl)',
};
const headerStyle: CSSProperties = {
  display: 'flex',
  alignItems: 'flex-start',
  justifyContent: 'space-between',
  gap: 'var(--rb-space-lg)',
  flexWrap: 'wrap',
};
const pageTitleStyle: CSSProperties = {
  fontSize: 'var(--rb-text-2xl)',
  lineHeight: 'var(--rb-leading-2xl)',
  fontWeight: 700,
  letterSpacing: 0,
  margin: 0,
  color: 'var(--rb-text)',
};
const pageSubStyle: CSSProperties = {
  fontSize: 'var(--rb-text-md)',
  lineHeight: 'var(--rb-leading-md)',
  color: 'var(--rb-muted)',
  margin: 'var(--rb-space-sm) 0 0',
  maxWidth: 620,
};
const tileRowStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit,minmax(178px,1fr))',
  gap: 'var(--rb-space-md)',
};
const tileStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-2xs)',
  padding: 'var(--rb-space-lg)',
  background: 'var(--rb-surface)',
  border: '1px solid var(--rb-border)',
  borderRadius: 'var(--rb-card-radius)',
  boxShadow: 'var(--rb-elev-raised)',
};
const tileLabelStyle: CSSProperties = {
  fontSize: 'var(--rb-text-xs)',
  lineHeight: 'var(--rb-leading-xs)',
  fontWeight: 700,
  letterSpacing: '0.04em',
  textTransform: 'uppercase',
  color: 'var(--rb-muted)',
};
const tileValueStyle: CSSProperties = {
  fontSize: 'var(--rb-text-2xl)',
  lineHeight: 'var(--rb-leading-2xl)',
  fontVariantNumeric: 'tabular-nums',
};
const columnsStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit,minmax(min(100%,380px),1fr))',
  gap: 'var(--rb-space-lg)',
  alignItems: 'start',
};
const panelStyle: CSSProperties = {
  background: 'var(--rb-surface)',
  borderRadius: 'var(--rb-card-radius)',
  border: '1px solid var(--rb-border)',
  boxShadow: 'var(--rb-elev-raised)',
  overflow: 'hidden',
};
const panelHeaderStyle: CSSProperties = {
  padding: 'var(--rb-space-lg) var(--rb-space-lg) var(--rb-space-md)',
  borderBottom: '1px solid var(--rb-border-soft)',
};
const panelTitleStyle: CSSProperties = {
  fontSize: 'var(--rb-text-md)',
  lineHeight: 'var(--rb-leading-md)',
  fontWeight: 800,
  margin: '0 0 var(--rb-space-2xs)',
};
const mutedStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  color: 'var(--rb-muted)',
  margin: 0,
};
const stateBoxStyle: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  gap: 'var(--rb-space-md)',
  padding: 'var(--rb-space-lg)',
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  color: 'var(--rb-muted)',
};
const rowStyle: CSSProperties = {
  padding: 'var(--rb-space-md) var(--rb-space-lg)',
  borderTop: '1px solid var(--rb-surface-muted)',
};
const rowNameStyle: CSSProperties = {
  fontSize: 'var(--rb-text-base)',
  lineHeight: 'var(--rb-leading-base)',
};
const pillRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-sm)',
  alignItems: 'center',
  flexWrap: 'wrap',
};
const summaryStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  color: 'var(--rb-text-body)',
  margin: 'var(--rb-space-sm) 0 0',
};
const weightListStyle: CSSProperties = {
  marginTop: 'var(--rb-space-md)',
  display: 'grid',
  gap: 'var(--rb-space-sm)',
};
const weightRowStyle: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  gap: 'var(--rb-space-sm)',
  flexWrap: 'wrap',
};
const weightSourceStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  fontWeight: 700,
  color: 'var(--rb-text-body)',
  flex: '0 0 148px',
  minWidth: 0,
};
const weightTrackStyle: CSSProperties = {
  flex: '1 1 120px',
  height: 7,
  borderRadius: 'var(--rb-radius-control)',
  background: 'var(--rb-border-soft)',
  overflow: 'hidden',
  display: 'block',
  minWidth: 80,
};
const weightBarStyle: CSSProperties = {
  display: 'block',
  height: '100%',
  borderRadius: 'var(--rb-radius-control)',
  background: 'var(--rb-teal)',
};
const weightValueStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  fontWeight: 700,
  color: 'var(--rb-text)',
  width: 40,
  textAlign: 'right',
};
const deltaStyle: CSSProperties = {
  fontSize: 'var(--rb-text-xs)',
  lineHeight: 'var(--rb-leading-xs)',
  fontWeight: 700,
};
const sessionListStyle: CSSProperties = {
  listStyle: 'none',
  margin: 0,
  padding: 'var(--rb-space-md) var(--rb-space-lg)',
  display: 'grid',
  gap: 'var(--rb-space-sm)',
};
const sessionButtonStyle: CSSProperties = {
  width: '100%',
  display: 'flex',
  alignItems: 'center',
  gap: 'var(--rb-space-sm)',
  flexWrap: 'wrap',
  padding: 'var(--rb-space-sm) var(--rb-space-md)',
  background: 'var(--rb-surface)',
  border: '1px solid var(--rb-border-soft)',
  borderRadius: 'var(--rb-radius-control)',
  cursor: 'pointer',
  textAlign: 'left',
};
const sessionNameStyle: CSSProperties = {
  fontSize: 'var(--rb-text-base)',
  lineHeight: 'var(--rb-leading-base)',
  fontWeight: 700,
  color: 'var(--rb-text)',
};
const detailStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-md)',
  padding: 'var(--rb-space-lg)',
  borderTop: '1px solid var(--rb-border-soft)',
};
const detailHeadStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-sm)',
  alignItems: 'center',
  flexWrap: 'wrap',
};
const detailNameStyle: CSSProperties = {
  fontSize: 'var(--rb-text-md)',
  lineHeight: 'var(--rb-leading-md)',
  fontWeight: 800,
  color: 'var(--rb-text)',
};
const metaRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-md)',
  flexWrap: 'wrap',
};
const pairStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-md)',
  padding: 'var(--rb-space-md)',
  background: 'var(--rb-surface-muted)',
  borderRadius: 'var(--rb-radius-control)',
};
const pairPromptStyle: CSSProperties = {
  fontSize: 'var(--rb-text-base)',
  lineHeight: 'var(--rb-leading-base)',
  fontWeight: 700,
  margin: 0,
  color: 'var(--rb-text)',
};
const pairGridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit,minmax(min(100%,240px),1fr))',
  gap: 'var(--rb-space-md)',
};
const candidateStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-sm)',
  padding: 'var(--rb-space-md)',
  background: 'var(--rb-surface)',
  border: '1px solid var(--rb-border-soft)',
  borderRadius: 'var(--rb-radius-control)',
};
const candidateSubjectStyle: CSSProperties = {
  fontSize: 'var(--rb-text-base)',
  lineHeight: 'var(--rb-leading-base)',
  fontWeight: 700,
  margin: 0,
  color: 'var(--rb-text)',
};
const candidateBodyStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  margin: 0,
  color: 'var(--rb-text-body)',
  whiteSpace: 'pre-wrap',
};
const fieldLabelStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  fontWeight: 700,
  color: 'var(--rb-text-body)',
};
const textareaStyle: CSSProperties = {
  width: '100%',
  boxSizing: 'border-box',
  padding: 'var(--rb-space-sm)',
  border: '1px solid var(--rb-border)',
  borderRadius: 'var(--rb-radius-control)',
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  fontFamily: 'inherit',
  resize: 'vertical',
};
const actionRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-sm)',
  flexWrap: 'wrap',
  alignItems: 'center',
};
const stageNoteStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-2xs)',
  padding: 'var(--rb-space-md)',
  background: 'var(--rb-surface-muted)',
  borderRadius: 'var(--rb-radius-control)',
};
const stageNoteHeadlineStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
};
const appliedStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-sm)',
  padding: 'var(--rb-space-md)',
  border: '1px solid var(--rb-border-soft)',
  borderRadius: 'var(--rb-radius-control)',
};
