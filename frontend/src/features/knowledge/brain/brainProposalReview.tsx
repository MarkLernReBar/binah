import { useId, useRef, useEffect, type ReactNode, type RefCallback } from 'react';
import { Banner, Button, Card, EmptyState, Pill, Skeleton, Textarea } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { formatInstant } from '@/lib/time/formatInstant';
import type { BrainFailure } from './brainAdapter';
import type {
  BrainAcceptResult,
  BrainClaimSnapshot,
  BrainProposalPreview,
  BrainProposalSelection,
  BrainReviewedSnapshot,
} from './brainContracts';
import { BrainProposalBody } from './brainProposalBody';
import { brainGroupLabel, brainTypeGroup, brainTypeLabel } from './brainPageTypes';
import {
  acceptLabel,
  acceptSentence,
  acceptingLabel,
  bodyComparisonNote,
  comparisonLines,
  factSourceWords,
  proposalProvenance,
  titleChangeSentence,
  type ProposalOrigin,
} from './brainProposalText';
import { plainClaimText } from './plainBrainText';

/** Who made a change, in words. Raw actor keys never reach the screen. */
export function brainActorLabel(actor: string): string {
  if (actor.startsWith('user:')) return 'A teammate';
  if (actor.startsWith('aria:')) return 'Aria';
  return 'An automated process';
}

export function brainAuthorKindLabel(kind: string): string {
  if (kind === 'member') return 'a teammate';
  if (kind === 'agent') return 'an agent';
  return 'the system';
}

/**
 * When a proposal was made, as a person reads it: the display zone's day and clock
 * (spec 6.4.1), never the wire's ISO string. The year is always shown because a
 * proposal is a stored historical instant, and an unreadable value says so.
 */
export function proposedAtLabel(iso: string | null | undefined, timeZone?: string): string {
  return formatInstant(iso, timeZone, { withYear: true }) || 'Not recorded';
}

export function FailureBanner({
  failure,
  onReload,
}: {
  failure: BrainFailure;
  onReload?: () => void;
}) {
  return (
    <div className="brain-failure" role="alert">
      <Banner
        tone={failure.kind === 'failed' || failure.kind === 'outcome_unknown' ? 'danger' : 'warn'}
        title={
          failure.kind === 'denied'
            ? 'Access unavailable'
            : failure.kind === 'outcome_unknown'
              ? 'Acceptance outcome unknown'
              : 'This did not go through'
        }
        message={failure.message}
        dismissible={false}
      />
      {onReload && failure.kind !== 'denied' && failure.kind !== 'outcome_unknown' ? (
        <Button label="Reload" variant="secondary" size="sm" icon="refresh" onClick={onReload} />
      ) : null}
    </div>
  );
}

export function LoadingRows({ label = 'Loading the Brain' }: { label?: string }) {
  return (
    <div className="brain-loading" aria-label={label} role="status">
      <Skeleton height={96} radius={16} />
      <Skeleton height={96} radius={16} />
    </div>
  );
}

export type ReviewItem = {
  key: string;
  title: string;
  /** The page type this row's own payload carries; `null` for claim and edit rows. */
  typeKey: string | null;
  /** What kind of proposal this is when the title does not say it; `''` when the chips do. */
  kindLine: string;
  /** One plain line about the proposal; `''` when the payload carries nothing to summarise. */
  summary: string;
  /** Who proposed it, from the queue's own resolved fields; absent for a claim row. */
  origin: ProposalOrigin | null;
  /** What a decision about this row names; the request itself is untouched by this slice. */
  selection: BrainProposalSelection;
};

export type SelectedReview = ReviewItem & {
  generation: number;
  scopeKey: string;
};

export type PreviewState =
  | { kind: 'unselected' }
  | { kind: 'loading' }
  | { kind: 'ready'; preview: BrainProposalPreview }
  | { kind: 'load_failed'; failure: BrainFailure }
  | { kind: 'unavailable'; failure: BrainFailure }
  | { kind: 'conflict'; failure: BrainFailure; staleEdit: boolean }
  | { kind: 'submitting'; preview: BrainProposalPreview }
  | {
      kind: 'accepted';
      reviewed: BrainReviewedSnapshot | null;
      result: Pick<BrainAcceptResult, 'revision_version'>;
      readback: 'loading' | 'confirmed' | 'failed';
    }
  | {
      kind: 'outcome_unknown';
      failure: BrainFailure;
      reviewed: BrainReviewedSnapshot | null;
      checking: boolean;
    };

/** The type and filing group a page belongs to, as the Library prints them. */
export function BrainTypeChips({ pageType }: { pageType: string | null | undefined }) {
  const label = brainTypeLabel(pageType);
  if (!label) return null;
  const group = brainTypeGroup(pageType);
  return (
    <div className="brain-chips">
      <Pill label={label} tone="accent" size="sm" />
      {group ? <Pill label={brainGroupLabel(group)} size="sm" /> : null}
    </div>
  );
}

/** Asking why, once: the row's fast path and the open review share this form. */
export function DismissReasonForm({
  reason,
  busy,
  onReasonChange,
  onDismiss,
  onCancel,
}: {
  reason: string;
  busy: boolean;
  onReasonChange: (reason: string) => void;
  onDismiss: (reason: string) => void;
  onCancel: () => void;
}) {
  const reasonId = useId();
  const tooLong = reason.length > 2_000;
  return (
    <div className="brain-reason">
      <label htmlFor={reasonId} className="rb-type-body-sm">
        Why are you dismissing this?
      </label>
      <Textarea
        id={reasonId}
        value={reason}
        maxLength={2_000}
        aria-describedby={`${reasonId}-limit`}
        aria-invalid={tooLong || undefined}
        onChange={event => onReasonChange(event.currentTarget.value)}
        placeholder="A short reason, kept with the decision."
      />
      <span
        id={`${reasonId}-limit`}
        className="brain-meta rb-type-meta"
        role={tooLong ? 'alert' : undefined}
      >
        {tooLong
          ? 'The reason must be 2,000 characters or fewer.'
          : `${reason.length} of 2,000 characters`}
      </span>
      <div className="brain-actions">
        <Button
          label="Dismiss with this reason"
          variant="danger"
          size="sm"
          disabled={busy || !reason.trim() || tooLong}
          onClick={() => onDismiss(reason.trim())}
        />
        <Button
          label="Keep it in the queue"
          variant="ghost"
          size="sm"
          disabled={busy}
          onClick={onCancel}
        />
      </div>
    </div>
  );
}

export function Proposal({
  item,
  children,
  busy,
  selected,
  cardOwnsDismiss,
  failure,
  dismissing,
  reason,
  reviewButtonRef,
  onReview,
  onStartDismiss,
  onReasonChange,
  onDismiss,
  onCancelDismiss,
  review,
}: {
  item: ReviewItem;
  children?: ReactNode;
  busy: boolean;
  selected: boolean;
  /** The open card owns the one Dismiss control, so the row must not render a second. */
  cardOwnsDismiss: boolean;
  failure: BrainFailure | null;
  dismissing: boolean;
  reason: string;
  reviewButtonRef: RefCallback<HTMLButtonElement>;
  onReview: (item: ReviewItem) => void;
  onStartDismiss: (item: ReviewItem) => void;
  onReasonChange: (reason: string) => void;
  onDismiss: (item: ReviewItem, reason: string) => void;
  onCancelDismiss: () => void;
  review?: ReactNode;
}) {
  return (
    <li
      className="brain-proposal"
      data-proposal-key={item.key}
      data-selected={selected || undefined}
    >
      <div className="brain-proposal-head">
        <strong className="rb-type-body">{item.title}</strong>
      </div>
      <BrainTypeChips pageType={item.typeKey} />
      {item.kindLine ? <p className="brain-proposal-kind rb-type-meta">{item.kindLine}</p> : null}
      {item.summary ? (
        <p className="brain-proposal-summary rb-type-body-sm">{item.summary}</p>
      ) : null}
      {item.origin ? (
        <p className="brain-proposal-origin rb-type-meta">{proposalProvenance(item.origin)}</p>
      ) : null}
      {children}
      {dismissing && !cardOwnsDismiss ? (
        <DismissReasonForm
          reason={reason}
          busy={busy}
          onReasonChange={onReasonChange}
          onDismiss={dismissed => onDismiss(item, dismissed)}
          onCancel={onCancelDismiss}
        />
      ) : (
        <div className="brain-actions">
          <Button
            ref={reviewButtonRef}
            label={selected ? 'Reviewing proposal' : 'Review proposal'}
            size="sm"
            disabled={busy || dismissing}
            aria-expanded={selected}
            onClick={() => onReview(item)}
          />
          {cardOwnsDismiss ? null : (
            <Button
              label="Dismiss"
              variant="secondary"
              size="sm"
              disabled={busy || dismissing}
              onClick={() => onStartDismiss(item)}
            />
          )}
        </div>
      )}
      {failure && !cardOwnsDismiss ? <FailureBanner failure={failure} /> : null}
      {review}
    </li>
  );
}

/** Where one fact came from, in the words a reader uses - shared by the row and the card. */
export function BrainFactSource({ sourceRef }: { sourceRef: string }) {
  return <span className="brain-fact-source-text">Source: {factSourceWords(sourceRef)}</span>;
}

/** Facts a reader can check, each with where it came from in words. */
function FactList({ claims }: { claims: BrainClaimSnapshot[] }) {
  const zone = useDisplayTimeZone();
  return (
    <ul className="brain-fact-list">
      {claims.map(claim => (
        <li key={claim.claim_id} className="brain-fact">
          <p className="rb-type-body">{plainClaimText(claim.text)}</p>
          <p className="brain-fact-source rb-type-meta">
            <BrainFactSource sourceRef={claim.source_ref} />
            {claim.observed_at ? <span>· {proposedAtLabel(claim.observed_at, zone)}</span> : null}
          </p>
        </li>
      ))}
    </ul>
  );
}

function FactsSection({ claims, noneCopy }: { claims: BrainClaimSnapshot[]; noneCopy: string }) {
  return (
    <section className="brain-review-section" aria-label="Facts included">
      <h4 className="rb-type-title-sm">Facts included ({claims.length})</h4>
      {claims.length ? <FactList claims={claims} /> : <p className="rb-type-body-sm">{noneCopy}</p>}
    </section>
  );
}

/** The body as the reader renders it, never as the stored text. */
function WhatItSays({ body }: { body: string }) {
  return (
    <section className="brain-review-section brain-review-what" aria-label="What it says">
      <h4 className="rb-type-title-sm">What it says</h4>
      <BrainProposalBody body={body} />
    </section>
  );
}

/**
 * A page edit's change, as a person compares two versions: the title in a sentence and the text
 * marked word by word. The raw diff stays in the administrator details, and so does the legend.
 */
function WhatChanged({ preview }: { preview: BrainProposalPreview }) {
  const base = preview.base.kind === 'revision' ? preview.base.content : null;
  const note = base ? bodyComparisonNote(base.body, preview.proposed.body) : null;
  const compared = base && !note ? comparisonLines(base.body, preview.proposed.body) : [];
  return (
    <section className="brain-review-section brain-review-what" aria-label="What changed">
      <h4 className="rb-type-title-sm">What changed</h4>
      {base ? (
        <p className="rb-type-body">{titleChangeSentence(base.title, preview.proposed.title)}</p>
      ) : null}
      {preview.proposed.body === '' && base ? (
        <p className="rb-type-body-sm">This change leaves the page with no text.</p>
      ) : null}
      {note ? (
        <p className="rb-type-body-sm">{note}</p>
      ) : (
        <ol className="brain-comparison">
          {compared.map((line, position) => (
            <li key={position} className="brain-comparison-line" data-change={line.kind}>
              {line.segments.length === 0 ? (
                <span aria-hidden="true">&nbsp;</span>
              ) : (
                line.segments.map((segment, index) =>
                  segment.kind === 'added' ? (
                    <ins key={index} className="brain-mark-added">
                      {segment.text}
                    </ins>
                  ) : segment.kind === 'removed' ? (
                    <del key={index} className="brain-mark-removed">
                      {segment.text}
                    </del>
                  ) : (
                    <span key={index}>{segment.text}</span>
                  )
                )
              )}
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

function metadataSummary(preview: BrainProposalPreview): string {
  const metadata = preview.proposed.business_metadata;
  if (!metadata) return 'Not recorded';
  const entries = Object.entries(metadata).map(([key, value]) => [
    key.replaceAll('_', ' '),
    value === null
      ? 'Not recorded'
      : Array.isArray(value)
        ? value.join(', ') || 'Not recorded'
        : String(value),
  ]);
  return entries.length
    ? entries.map(([key, value]) => `${key}: ${value}`).join(' · ')
    : 'Not recorded';
}

/**
 * Everything an administrator asks for and a reader never needs: the wire's own values. Closed by
 * default, so the audit trail is one click away and the plain card is what opens.
 */
function AdministratorDetails({ preview }: { preview: BrainProposalPreview }) {
  const base = preview.base.kind === 'revision' ? preview.base.content : null;
  return (
    <details className="brain-admin-details">
      <summary className="rb-type-body-sm">Administrator details</summary>
      <dl className="brain-fields rb-type-body-sm">
        <div>
          <dt>Page address</dt>
          <dd>{preview.target.page_slug}</dd>
        </div>
        <div>
          <dt>Proposer reference</dt>
          <dd>{preview.proposer.actor_ref ?? 'Not recorded'}</dd>
        </div>
        <div>
          <dt>Exact time</dt>
          <dd>
            <time dateTime={preview.proposer.proposed_at}>{preview.proposer.proposed_at}</time>
          </dd>
        </div>
        <div>
          <dt>Based on</dt>
          <dd>{base ? `Version ${preview.base.version}` : 'No earlier version'}</dd>
        </div>
        <div>
          <dt>Business metadata</dt>
          <dd>{metadataSummary(preview)}</dd>
        </div>
      </dl>
      {base ? (
        <div className="brain-diff-block">
          <h5 className="rb-type-body">Technical comparison</h5>
          <p className="brain-diff-legend rb-type-meta">
            Lines beginning with − were removed. Lines beginning with + were added.
          </p>
          <pre className="rb-type-body-sm">
            {preview.diff.title_changed ? preview.diff.title_unified : 'The title is unchanged.'}
          </pre>
          <pre className="rb-type-body-sm">
            {preview.diff.body_changed ? preview.diff.body_unified : 'The text is unchanged.'}
          </pre>
        </div>
      ) : (
        <p className="rb-type-body-sm">No earlier version to compare.</p>
      )}
    </details>
  );
}

function WhereItCameFrom({
  preview,
  origin,
}: {
  preview: BrainProposalPreview;
  origin: ProposalOrigin | null;
}) {
  const zone = useDisplayTimeZone();
  return (
    <section className="brain-review-section" aria-label="Where it came from">
      <h4 className="rb-type-title-sm">Where it came from</h4>
      {origin ? <p className="rb-type-body">{proposalProvenance(origin)}</p> : null}
      {preview.reason ? (
        <p className="rb-type-body">Why it was suggested: {preview.reason}</p>
      ) : null}
      <p className="rb-type-meta">
        Suggested{' '}
        <time dateTime={preview.proposer.proposed_at}>
          {proposedAtLabel(preview.proposer.proposed_at, zone)}
        </time>
      </p>
    </section>
  );
}

/** The card's readable body: what it says, what it contains, and where it came from. */
function ProposalBody({
  preview,
  origin,
}: {
  preview: BrainProposalPreview;
  origin: ProposalOrigin | null;
}) {
  const added = new Set(preview.diff.claims_added);
  const addedClaims = preview.proposed.claims.filter(claim => added.has(claim.claim_id));
  if (preview.target.kind === 'claim') {
    return (
      <>
        <section className="brain-review-section brain-review-what" aria-label="What it says">
          <h4 className="rb-type-title-sm">What it says</h4>
          {addedClaims.length ? (
            <FactList claims={addedClaims} />
          ) : (
            <p className="rb-type-body-sm">This fact is no longer part of the proposal.</p>
          )}
        </section>
        <WhereItCameFrom preview={preview} origin={origin} />
        <AdministratorDetails preview={preview} />
      </>
    );
  }
  const nothingToSay = preview.proposed.claims.length === 0 && preview.proposed.body === '';
  return (
    <>
      {preview.target.kind === 'edit' ? (
        <WhatChanged preview={preview} />
      ) : (
        <WhatItSays body={preview.proposed.body} />
      )}
      {nothingToSay ? null : (
        <FactsSection
          claims={preview.proposed.claims}
          noneCopy="This page has no cited facts; it is readable text only."
        />
      )}
      <WhereItCameFrom preview={preview} origin={origin} />
      <AdministratorDetails preview={preview} />
    </>
  );
}

export function ProposalReview({
  item,
  state,
  headingRef,
  canManage,
  busy,
  ownsDismiss,
  failure,
  dismissing,
  reason,
  onReasonChange,
  onStartDismiss,
  onDismiss,
  onCancelDismiss,
  onReload,
  onClose,
  onAccept,
  onRecoverUnknown,
}: {
  item: SelectedReview;
  state: PreviewState;
  headingRef: RefCallback<HTMLHeadingElement>;
  canManage: boolean;
  /** The queue's own lock: a submit, an acceptance check or a dismiss in flight. */
  busy: boolean;
  /**
   * True when this card must carry the one Dismiss control: the preview is ready, or the row is
   * off screen behind a filter. False keeps the row's own Dismiss and renders none here, so two
   * reason forms can never be open at once.
   */
  ownsDismiss: boolean;
  /** A dismiss failure for this row, rendered here when the row itself is off screen. */
  failure: BrainFailure | null;
  dismissing: boolean;
  reason: string;
  onReasonChange: (reason: string) => void;
  onStartDismiss: () => void;
  onDismiss: (reason: string) => void;
  onCancelDismiss: () => void;
  onReload: () => void;
  onClose: () => void;
  onAccept: () => void;
  onRecoverUnknown: () => void;
}) {
  const titleId = useId();
  const dismissButton = useRef<HTMLButtonElement | null>(null);
  const returnFocus = useRef(false);
  useEffect(() => {
    if (returnFocus.current && !dismissing) {
      returnFocus.current = false;
      dismissButton.current?.focus();
    }
  }, [dismissing]);
  const preview = state.kind === 'ready' || state.kind === 'submitting' ? state.preview : null;
  const pageType = preview?.proposed.page_type ?? item.typeKey;
  // A page is named by the title that will be stored; a fact is named by the fact.
  const headingTitle =
    preview && preview.target.kind !== 'claim' ? preview.proposed.title : item.title;
  const cancelDismiss = () => {
    returnFocus.current = true;
    onCancelDismiss();
  };
  return (
    <section className="brain-inline-review" aria-labelledby={titleId}>
      <div className="brain-inline-review-heading">
        <h3 id={titleId} ref={headingRef} tabIndex={-1} className="rb-type-title-sm">
          Review: {headingTitle}
        </h3>
        {state.kind !== 'submitting' && state.kind !== 'outcome_unknown' ? (
          <Button label="Close review" variant="ghost" size="sm" onClick={onClose} />
        ) : null}
      </div>
      <BrainTypeChips pageType={pageType} />
      {state.kind === 'loading' ? (
        <p className="rb-type-body" role="status" aria-busy="true">
          Loading the full proposal…
        </p>
      ) : null}
      {state.kind === 'load_failed' ? (
        <>
          <FailureBanner failure={state.failure} onReload={onReload} />
          <p className="brain-action-explanation rb-type-body-sm">
            Accept is unavailable until a complete matching preview loads.
          </p>
        </>
      ) : null}
      {state.kind === 'unavailable' ? <FailureBanner failure={state.failure} /> : null}
      {state.kind === 'conflict' ? (
        <>
          <FailureBanner
            failure={state.failure}
            onReload={state.staleEdit ? undefined : onReload}
          />
          {state.staleEdit ? (
            <p className="brain-action-explanation rb-type-body-sm">
              This edit is based on an older version and cannot be accepted. Return to the queue.
            </p>
          ) : null}
        </>
      ) : null}
      {state.kind === 'outcome_unknown' ? (
        <>
          <FailureBanner failure={state.failure} />
          <Button
            label={state.checking ? 'Checking acceptance…' : 'Check acceptance result'}
            disabled={state.checking || !state.reviewed}
            variant="secondary"
            size="sm"
            icon="refresh"
            onClick={onRecoverUnknown}
          />
        </>
      ) : null}
      {preview ? <ProposalBody preview={preview} origin={item.origin} /> : null}
      {dismissing && ownsDismiss ? (
        <DismissReasonForm
          reason={reason}
          busy={busy}
          onReasonChange={onReasonChange}
          onDismiss={onDismiss}
          onCancel={cancelDismiss}
        />
      ) : null}
      {preview && state.kind !== 'accepted' && !dismissing && ownsDismiss ? (
        <div className="brain-final-action">
          <p className="brain-final-consequence rb-type-body">{acceptSentence(preview)}</p>
          <div className="brain-final-buttons">
            <Button
              ref={dismissButton}
              label="Dismiss"
              variant="secondary"
              size="sm"
              disabled={busy}
              onClick={onStartDismiss}
            />
            <Button
              label={
                state.kind === 'submitting'
                  ? acceptingLabel(preview.target.kind)
                  : acceptLabel(preview.target.kind)
              }
              status={state.kind === 'submitting' ? 'loading' : 'idle'}
              disabled={!canManage || state.kind !== 'ready' || busy}
              onClick={onAccept}
            />
          </div>
          <p className="brain-final-note rb-type-meta">Dismiss keeps it out of the Brain.</p>
          {!canManage ? (
            <p className="brain-action-explanation rb-type-body-sm">
              Administrator access is required to accept this proposal.
            </p>
          ) : null}
          {state.kind === 'submitting' ? (
            <p className="rb-type-body-sm" role="status">
              {acceptingLabel(preview.target.kind)}
            </p>
          ) : null}
        </div>
      ) : null}
      {ownsDismiss &&
      !preview &&
      !dismissing &&
      state.kind !== 'accepted' &&
      state.kind !== 'outcome_unknown' ? (
        <div className="brain-final-action">
          <div className="brain-final-buttons">
            <Button
              ref={dismissButton}
              label="Dismiss"
              variant="secondary"
              size="sm"
              disabled={busy}
              onClick={onStartDismiss}
            />
          </div>
          <p className="brain-final-note rb-type-meta">Dismiss keeps it out of the Brain.</p>
        </div>
      ) : null}
      {failure ? <FailureBanner failure={failure} /> : null}
    </section>
  );
}

type QueueNoticeProps =
  | { kind: 'denied' | 'empty' }
  | { kind: 'error'; failure: BrainFailure; onReload: () => void };
export function QueueNotice(props: QueueNoticeProps) {
  if (props.kind === 'denied') {
    return (
      <Card>
        <EmptyState
          glyph="shield"
          title="Only admins can review proposals"
          body="Your current Company Brain access does not allow proposal review."
        />
      </Card>
    );
  }
  if (props.kind === 'empty') {
    return (
      <Card>
        <EmptyState
          glyph="shield"
          title="Nothing is waiting for review"
          body="New pages, facts and edits appear here for an administrator to review."
        />
      </Card>
    );
  }
  if (props.kind === 'error') {
    const { failure, onReload } = props;
    return (
      <Card>
        <EmptyState
          glyph={failure.kind === 'denied' ? 'shield' : 'refresh'}
          title={
            failure.kind === 'denied'
              ? 'Only admins can review proposals'
              : 'The review queue did not load'
          }
          body={failure.message}
        >
          {failure.kind === 'denied' ? null : (
            <Button label="Load the queue again" icon="refresh" onClick={onReload} />
          )}
        </EmptyState>
      </Card>
    );
  }
}

export function AcceptanceReadback({
  state,
  onRetry,
}: {
  state: Extract<PreviewState, { kind: 'accepted' }>;
  onRetry: () => void;
}) {
  return (
    <div className="brain-acceptance-readback" role="status">
      <Banner
        tone="success"
        title={`Accepted into Company Brain, version ${state.result.revision_version}.`}
        message={
          state.readback === 'confirmed'
            ? 'The saved page matches the proposal you reviewed.'
            : state.readback === 'failed'
              ? 'Accepted; the saved page could not be loaded.'
              : 'Loading the saved page…'
        }
        dismissible={false}
      />
      {state.readback === 'failed' && state.reviewed ? (
        <Button
          label="Load the saved page again"
          variant="secondary"
          size="sm"
          icon="refresh"
          onClick={onRetry}
        />
      ) : null}
    </div>
  );
}
