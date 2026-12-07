import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { Button, Card, Chip, EmptyState, Input } from '@/design-system';
import { SEARCH_DEBOUNCE_MS, useDebouncedValue } from '@/app/useDebouncedValue';
import {
  AcceptanceReadback,
  BrainFactSource,
  LoadingRows,
  Proposal,
  ProposalReview,
  QueueNotice,
  type PreviewState,
  type ReviewItem,
  type SelectedReview,
} from './brainProposalReview';
export { brainActorLabel, brainAuthorKindLabel } from './brainProposalReview';

import { useEntitlements } from '@/data/useEntitlements';
import { useSessionIdentity } from '@/data/useSessionIdentity';

import {
  acceptBrainProposal,
  brainDecisionFailure,
  brainFailure,
  brainPreviewFailure,
  dismissBrainProposal,
  fetchBrainProposalPreview,
  fetchBrainQueue,
  readBackBrainAcceptance,
  reconcileBrainAcceptance,
  type BrainFailure,
} from './brainAdapter';
import type {
  BrainAcceptResult,
  BrainProposalSelection,
  BrainQueue,
  BrainQueueGroup,
  BrainQueueQuery,
  BrainReviewedSnapshot,
} from './brainContracts';
import { BrainAcceptAll } from './BrainAcceptAllDialog';
import { QUEUE_GROUPS } from './brainBulkAccept';
import { BrainCorePackCard, BrainKnowledgeStudioCard } from './BrainCorePackCard';
import { BrainDreamingSection } from './BrainDreamingReport';
import { BrainKnowledgeComposer } from './BrainKnowledgeComposer';
import { BrainRetirementReview } from './BrainRetirementReview';
import { MaintenanceReview } from './MaintenanceReviewPanel';
import { plainClaimText, plainProposalTitle } from './plainBrainText';
import { oneLineSummary, plainReaderText } from './brainProposalText';
import {
  BRAIN_QUEUE_KEY,
  brainQueueQueryKey,
  brainQueueScopeKey,
  canSubmitBrainKnowledge,
  isAdminRole,
} from './useWaitingBrainPages';
import './BrainPanel.css';

export { isAdminRole } from './useWaitingBrainPages';

const PAGES_KEY = ['brain-pages'] as const;
const HISTORY_KEY = ['brain-history'] as const;

/** The field keys the server bounds; the box carries the same bound so a paste is not a 400. */
const MAX_QUEUE_QUERY_CHARS = 200;

/**
 * One row slot, one bound: a server summary is already cut at 160 characters
 * (`brain_review.SUMMARY_MAX_CHARS`), so the first-fact fallback is cut to the same length
 * rather than to `oneLineSummary`'s 140 default. Two rows in one list must not obey two lengths.
 */
const ROW_SUMMARY_CHARS = 160;

const NO_QUEUE: BrainQueue = {
  pages: [],
  claims: [],
  edits: [],
  total: 0,
  truncated: false,
  facets: { company: 0, market: 0, story: 0, motion: 0, memory: 0, support: 0, other: 0 },
};

function groupLabel(group: BrainQueueGroup): string {
  return QUEUE_GROUPS.find(entry => entry.key === group)?.label ?? '';
}

/**
 * What a filter that matches nothing says. It names the question that was asked and the
 * true waiting count, so an empty list can never be mistaken for an empty queue.
 */
function FilteredQueueEmpty({
  search,
  group,
  total,
  onClear,
}: {
  search: string;
  group: BrainQueueGroup | '';
  total: number;
  onClear: () => void;
}) {
  const label = group ? groupLabel(group) : '';
  const body = search
    ? `Nothing matches “${search}”${group ? ` in ${label}` : ''} among ${total} waiting.`
    : `Nothing is waiting in the ${label} group. ${total} waiting elsewhere.`;
  return (
    <Card>
      <EmptyState glyph="search" title="No proposals match this filter" body={body}>
        <Button label="Clear filters" variant="secondary" icon="refresh" onClick={onClear} />
      </EmptyState>
    </Card>
  );
}

function QueueView({ scopeKey, canManage }: { scopeKey: string | null; canManage: boolean }) {
  const queryClient = useQueryClient();
  const [searchText, setSearchText] = useState('');
  const [group, setGroup] = useState<BrainQueueGroup | ''>('');
  const groupCaptionId = useId();
  // One read per settled question, and an emptied box commits without waiting.
  const debouncedSearch = useDebouncedValue(searchText, SEARCH_DEBOUNCE_MS, next => !next.trim());
  const search = debouncedSearch.trim();
  const queueQuery: BrainQueueQuery = { q: search, group };
  const queue = useQuery({
    queryKey: brainQueueQueryKey(scopeKey, { q: search, group }),
    queryFn: () => fetchBrainQueue(queueQuery),
    enabled: Boolean(scopeKey && canManage),
    retry: false,
    // Keep the previous window while a narrowed read is in flight, so the filter bar
    // never unmounts and the caret stays in the search box.
    placeholderData: keepPreviousData,
  });
  // A failed narrowed read keeps the bar and the typed question: the last loaded queue is
  // the only honest thing to show while the error is reported in place of the list.
  const lastQueue = useRef<BrainQueue | null>(null);
  useEffect(() => {
    if (queue.data) lastQueue.current = queue.data;
  }, [queue.data]);
  const [selected, setSelected] = useState<SelectedReview | null>(null);
  const [previewState, setPreviewState] = useState<PreviewState>({
    kind: 'unselected',
  });
  const [dismissFailures, setDismissFailures] = useState<Record<string, BrainFailure>>({});
  // One reason form for the whole queue: whichever row or card currently owns it says which.
  const [dismissingKey, setDismissingKey] = useState<string | null>(null);
  const [dismissReason, setDismissReason] = useState('');
  const generation = useRef(0);
  const submitting = useRef(false);
  const previewAbort = useRef<AbortController | null>(null);
  const heading = useRef<HTMLHeadingElement | null>(null);
  const queueRoot = useRef<HTMLDivElement | null>(null);
  const reviewButtons = useRef(new Map<string, HTMLButtonElement>());

  const dismiss = useMutation({
    mutationFn: ({ selection, reason }: { selection: BrainProposalSelection; reason: string }) =>
      dismissBrainProposal(selection, reason),
  });

  const clearReview = (restoreFocus: boolean) => {
    const priorKey = selected?.key ?? null;
    previewAbort.current?.abort();
    previewAbort.current = null;
    generation.current += 1;
    submitting.current = false;
    setSelected(null);
    setPreviewState({ kind: 'unselected' });
    setDismissingKey(null);
    setDismissReason('');
    if (restoreFocus) {
      requestAnimationFrame(() => {
        (priorKey ? reviewButtons.current.get(priorKey) : null)?.focus();
        if (priorKey && !reviewButtons.current.get(priorKey)) queueRoot.current?.focus();
      });
    }
  };

  const selectedGeneration = selected?.generation ?? null;
  useEffect(() => {
    if (selectedGeneration !== null) heading.current?.focus();
  }, [selectedGeneration]);

  useEffect(() => {
    const clearSensitivePreview = () => {
      previewAbort.current?.abort();
      previewAbort.current = null;
      generation.current += 1;
      submitting.current = false;
      setSelected(null);
      setPreviewState({ kind: 'unselected' });
    };
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') clearSensitivePreview();
    };
    window.addEventListener('pagehide', clearSensitivePreview);
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.removeEventListener('pagehide', clearSensitivePreview);
      document.removeEventListener('visibilitychange', onVisibility);
      previewAbort.current?.abort();
      previewAbort.current = null;
      generation.current += 1;
      submitting.current = false;
    };
  }, []);

  useEffect(() => {
    if (!queue.isError || brainFailure(queue.error).kind !== 'denied') return;
    previewAbort.current?.abort();
    previewAbort.current = null;
    generation.current += 1;
    submitting.current = false;
    setPreviewState(state =>
      state.kind === 'outcome_unknown'
        ? {
            kind: 'outcome_unknown',
            reviewed: null,
            checking: false,
            failure: {
              kind: 'outcome_unknown',
              message: 'We could not confirm acceptance. Access is no longer available.',
            },
          }
        : { kind: 'unselected' }
    );
  }, [queue.error, queue.isError]);

  useEffect(() => {
    if (previewState.kind !== 'accepted' || !selected || !queue.data) return;
    const selectedStillPresent =
      queue.data.pages.some(page => `page:${page.page_id}` === selected.key) ||
      queue.data.claims.some(claim => `claim:${claim.claim_id}` === selected.key) ||
      queue.data.edits.some(edit => `edit:${edit.edit_id}` === selected.key);
    if (!selectedStillPresent) queueRoot.current?.focus();
  }, [previewState.kind, queue.data, selected]);

  const openReview = (item: ReviewItem) => {
    if (
      !scopeKey ||
      !canManage ||
      submitting.current ||
      previewState.kind === 'outcome_unknown' ||
      dismiss.isPending
    )
      return;
    previewAbort.current?.abort();
    const controller = new AbortController();
    previewAbort.current = controller;
    const requestGeneration = generation.current + 1;
    generation.current = requestGeneration;
    const current: SelectedReview = {
      ...item,
      generation: requestGeneration,
      scopeKey,
    };
    setSelected(current);
    setPreviewState({ kind: 'loading' });
    void fetchBrainProposalPreview(item.selection, controller.signal)
      .then(preview => {
        if (
          controller.signal.aborted ||
          generation.current !== requestGeneration ||
          current.scopeKey !== scopeKey
        )
          return;
        setPreviewState({ kind: 'ready', preview });
      })
      .catch(error => {
        if (controller.signal.aborted || generation.current !== requestGeneration) return;
        const failure = brainPreviewFailure(error);
        if (failure.kind === 'denied' || failure.kind === 'not_found') {
          setPreviewState({ kind: 'unavailable', failure });
        } else if (failure.kind === 'conflict') {
          setPreviewState({
            kind: 'conflict',
            failure,
            staleEdit: item.selection.kind === 'edit',
          });
        } else {
          setPreviewState({ kind: 'load_failed', failure });
        }
      });
  };

  const startDismiss = (item: ReviewItem) => {
    setDismissReason('');
    setDismissingKey(item.key);
  };

  const cancelDismiss = () => {
    setDismissingKey(null);
    setDismissReason('');
  };

  const runDismiss = (item: ReviewItem, reason: string) => {
    if (
      !scopeKey ||
      !canManage ||
      submitting.current ||
      dismiss.isPending ||
      previewState.kind === 'outcome_unknown'
    )
      return;
    setDismissFailures(current =>
      Object.fromEntries(Object.entries(current).filter(([key]) => key !== item.key))
    );
    dismiss.mutate(
      { selection: item.selection, reason },
      {
        onSuccess: () => {
          setDismissingKey(null);
          setDismissReason('');
          if (selected?.key === item.key) {
            clearReview(false);
            requestAnimationFrame(() => queueRoot.current?.focus());
          }
          void queryClient.invalidateQueries({ queryKey: BRAIN_QUEUE_KEY });
        },
        onError: error => {
          setDismissFailures(current => ({
            ...current,
            [item.key]: brainDecisionFailure(error),
          }));
        },
      }
    );
  };

  const readBackAccepted = async (
    current: SelectedReview,
    reviewed: BrainReviewedSnapshot,
    result: Pick<BrainAcceptResult, 'revision_version'>
  ) => {
    try {
      await readBackBrainAcceptance(reviewed, result.revision_version);
      if (generation.current === current.generation) {
        setPreviewState({
          kind: 'accepted',
          reviewed: null,
          result,
          readback: 'confirmed',
        });
      }
    } catch (error) {
      if (generation.current === current.generation) {
        setPreviewState({
          kind: 'accepted',
          reviewed: brainFailure(error).kind === 'denied' ? null : reviewed,
          result,
          readback: 'failed',
        });
      }
    }
  };

  const runAccept = () => {
    if (
      submitting.current ||
      !selected ||
      previewState.kind !== 'ready' ||
      !canManage ||
      selected.scopeKey !== scopeKey
    )
      return;
    const current = selected;
    const preview = previewState.preview;
    const reviewed: BrainReviewedSnapshot = {
      target: preview.target,
      base: preview.base,
      proposed: preview.proposed,
    };
    submitting.current = true;
    setPreviewState({ kind: 'submitting', preview });
    void acceptBrainProposal(current.selection, preview).then(
      result => {
        if (generation.current !== current.generation) return;
        submitting.current = false;
        setPreviewState({
          kind: 'accepted',
          reviewed,
          result,
          readback: 'loading',
        });
        void queryClient.invalidateQueries({ queryKey: BRAIN_QUEUE_KEY });
        void queryClient.invalidateQueries({ queryKey: PAGES_KEY });
        void queryClient.invalidateQueries({ queryKey: HISTORY_KEY });
        void readBackAccepted(current, reviewed, result);
      },
      error => {
        if (generation.current !== current.generation) return;
        submitting.current = false;
        const failure = brainDecisionFailure(error);
        if (failure.kind === 'conflict') {
          setPreviewState({ kind: 'conflict', failure, staleEdit: false });
        } else if (failure.kind === 'denied' || failure.kind === 'not_found') {
          setPreviewState({ kind: 'unavailable', failure });
        } else if (failure.kind === 'outcome_unknown') {
          setPreviewState({
            kind: 'outcome_unknown',
            failure,
            reviewed,
            checking: false,
          });
        } else {
          setPreviewState({ kind: 'load_failed', failure });
        }
      }
    );
  };

  const retryReadback = () => {
    if (!selected || previewState.kind !== 'accepted' || previewState.readback !== 'failed') return;
    const { reviewed, result } = previewState;
    if (!reviewed) return;
    setPreviewState({
      kind: 'accepted',
      reviewed,
      result,
      readback: 'loading',
    });
    void readBackAccepted(selected, reviewed, result);
  };

  const recoverUnknownOutcome = () => {
    if (
      !selected ||
      previewState.kind !== 'outcome_unknown' ||
      previewState.checking ||
      !previewState.reviewed
    )
      return;
    const current = selected;
    const state = previewState;
    const reviewed = previewState.reviewed;
    setPreviewState({ ...state, checking: true });
    void reconcileBrainAcceptance(reviewed)
      .then(revision => {
        if (generation.current !== current.generation) return;
        if (revision) {
          setPreviewState({
            kind: 'accepted',
            reviewed: null,
            readback: 'confirmed',
            result: {
              revision_version: revision.version,
            },
          });
          void queryClient.invalidateQueries({ queryKey: BRAIN_QUEUE_KEY });
        } else setPreviewState({ ...state, checking: false });
      })
      .catch(error => {
        if (generation.current !== current.generation) return;
        if (brainFailure(error).kind === 'denied') {
          setPreviewState({
            kind: 'outcome_unknown',
            reviewed: null,
            checking: false,
            failure: {
              kind: 'outcome_unknown',
              message: 'We could not confirm acceptance. Access is no longer available.',
            },
          });
        } else setPreviewState({ ...state, checking: false });
      });
  };

  if (!scopeKey || !canManage) return <QueueNotice kind="denied" />;
  if (queue.isPending) return <LoadingRows />;
  const retained = queue.data ?? lastQueue.current;
  const queueFailure = queue.isError ? brainFailure(queue.error) : null;
  // A narrowed read that fails keeps the filter bar and the typed question on screen; the
  // error takes the list's place. Only a denied read, or one with nothing ever loaded, is
  // the full-panel notice it always was.
  if (
    queueFailure &&
    previewState.kind !== 'outcome_unknown' &&
    (queueFailure.kind === 'denied' || !retained)
  ) {
    return (
      <QueueNotice kind="error" failure={queueFailure} onReload={() => void queue.refetch()} />
    );
  }
  const data: BrainQueue = retained ?? NO_QUEUE;

  const items: Array<ReviewItem & { content?: ReactNode }> = [
    ...data.pages.map(page => {
      const facts = page.claims.filter(
        claim =>
          !claim.source_ref.startsWith('brain_page_unlinked:integration-outcome-') &&
          !claim.text.includes('integration-outcome-')
      );
      const renderFact = (claim: (typeof facts)[number]) => (
        <li key={claim.claim_id}>
          {plainClaimText(claim.text)}
          <span className="brain-meta rb-type-meta">
            {' · '}
            <BrainFactSource sourceRef={claim.source_ref} />
          </span>
          {claim.replaces ? (
            <span className="brain-replaces rb-type-body-sm">
              Would replace: “{plainClaimText(claim.replaces.text)}”
              {claim.replaces.page_title ? ` (${claim.replaces.page_title})` : ''}. The old
              fact stays until an admin retires it below.
            </span>
          ) : null}
        </li>
      );
      return {
        key: `page:${page.page_id}`,
        title: plainProposalTitle(page.title),
        typeKey: page.page_type,
        kindLine: '',
        // The server's own one line about the page comes first, because it is the page's
        // text and not its first fact; `plainReaderText` only keeps a stored mark out of the
        // row. A backend that predates the key, or a page no fact describes, falls back to
        // the first fact (N2) and then to nothing at all.
        summary: page.summary
          ? plainReaderText(page.summary)
          : facts.length
            ? oneLineSummary(plainClaimText(facts[0]!.text), ROW_SUMMARY_CHARS)
            : '',
        origin: {
          kind: page.author_kind,
          ref: page.author_ref,
          name: page.author_name ?? null,
        },
        selection: {
          kind: 'page' as const,
          page_id: page.page_id,
          with_claims: true,
        },
        content: facts.length ? (
          <section className="brain-proposal-facts" aria-label="Facts included">
            <p className="brain-proposal-facts-label rb-type-meta">
              Facts included ({facts.length})
            </p>
            <ul className="brain-claims rb-type-body-sm">
              {(facts.length > 5 ? facts.slice(0, 3) : facts).map(renderFact)}
            </ul>
            {facts.length > 5 ? (
              <details className="brain-dream-group">
                <summary className="rb-type-meta">
                  Show {facts.length - 3} more facts
                </summary>
                <ul className="brain-claims rb-type-body-sm">
                  {facts.slice(3).map(renderFact)}
                </ul>
              </details>
            ) : null}
          </section>
        ) : undefined,
      };
    }),
    ...data.claims.map(claim => ({
      key: `claim:${claim.claim_id}`,
      title: plainClaimText(claim.text),
      // The queue carries no page type and no page name for a claim; the card names the page.
      typeKey: null,
      kindLine: 'New fact',
      summary: '',
      origin: null,
      selection: {
        kind: 'claim' as const,
        page_slug: claim.page_slug,
        claim_id: claim.claim_id,
      },
      content: (
        <p className="brain-meta rb-type-meta">
          <BrainFactSource sourceRef={claim.source_ref} />
        </p>
      ),
    })),
    ...data.edits.map(edit => ({
      key: `edit:${edit.edit_id}`,
      title: edit.title,
      typeKey: null,
      kindLine: 'Change to an existing page',
      // The recorded reason is the one line about this change; the card repeats it as a sentence.
      summary: edit.reason ? oneLineSummary(edit.reason) : '',
      origin: { ref: edit.proposed_by, name: edit.proposed_by_name ?? null },
      selection: {
        kind: 'edit' as const,
        page_id: edit.page_id,
        edit_id: edit.edit_id,
      },
    })),
  ];
  const selectedInList = selected ? items.some(item => item.key === selected.key) : false;
  // A selection that leaves the filtered list stays selected: it renders in the ONE detached
  // panel until it is decided or cleared, never as a second copy of the list. Only a state
  // with something to review renders there; `accepted` shows the receipt instead and
  // `unselected` has nothing to show.
  const detachedSelection =
    Boolean(selected) &&
    !selectedInList &&
    previewState.kind !== 'accepted' &&
    previewState.kind !== 'unselected' &&
    previewState.kind !== 'submitting';
  const filtered = Boolean(search) || Boolean(group);
  const noItems = items.length === 0;
  const showEmptyState =
    previewState.kind !== 'accepted' && previewState.kind !== 'outcome_unknown';
  const locked =
    previewState.kind === 'submitting' ||
    previewState.kind === 'outcome_unknown' ||
    dismiss.isPending;
  // The card carries the one Dismiss control when its preview can be decided, or when a filter has
  // taken the row off screen; otherwise the row keeps it. `Proposal` renders the same answer.
  const ownsDismiss =
    detachedSelection || previewState.kind === 'ready' || previewState.kind === 'submitting';
  const review = (current: SelectedReview) => (
    <ProposalReview
      item={current}
      state={previewState}
      headingRef={node => {
        heading.current = node;
      }}
      canManage={canManage}
      busy={locked}
      ownsDismiss={ownsDismiss}
      failure={dismissFailures[current.key] ?? null}
      dismissing={dismissingKey === current.key}
      reason={dismissReason}
      onReasonChange={setDismissReason}
      onStartDismiss={() => startDismiss(current)}
      onDismiss={reason => runDismiss(current, reason)}
      onCancelDismiss={cancelDismiss}
      onReload={() => openReview(current)}
      onClose={() => clearReview(true)}
      onAccept={runAccept}
      onRecoverUnknown={recoverUnknownOutcome}
    />
  );
  return (
    <div
      ref={queueRoot}
      tabIndex={-1}
      role="region"
      aria-label="Brain review queue"
      className="brain-queue-root"
    >
      <div className="brain-queue-summary">
        <p className="brain-queue-count rb-type-title-sm" aria-live="polite">
          {data.total} waiting
        </p>
        <BrainAcceptAll
          facets={data.facets}
          total={data.total}
          // The facts/edits row's exact remainder comes from total - facets; these two
          // only make the page-edit line say how many edits this view's read returned.
          edits={data.edits.length}
          truncated={data.truncated}
          search={search}
          group={group}
          disabled={locked}
          onSettled={() => {
            void queryClient.invalidateQueries({ queryKey: BRAIN_QUEUE_KEY });
            void queryClient.invalidateQueries({ queryKey: PAGES_KEY });
            void queryClient.invalidateQueries({ queryKey: HISTORY_KEY });
          }}
        />
      </div>
      <div className="brain-queue-filters" role="search" aria-label="Filter the review queue">
        <Input
          type="search"
          icon="search"
          aria-label="Search proposals"
          placeholder="Search titles, slugs and text"
          maxLength={MAX_QUEUE_QUERY_CHARS}
          value={searchText}
          onChange={event => setSearchText(event.currentTarget.value)}
        />
        <div className="brain-queue-groups">
          <p id={groupCaptionId} className="brain-queue-groups-label rb-type-meta">
            Waiting pages by group
          </p>
          <div className="brain-queue-chip-row" role="group" aria-labelledby={groupCaptionId}>
            {QUEUE_GROUPS.map(entry => (
              <Chip
                key={entry.key}
                label={`${entry.label} ${data.facets[entry.key]}`}
                selected={group === entry.key}
                onClick={() => setGroup(current => (current === entry.key ? '' : entry.key))}
              />
            ))}
          </div>
        </div>
      </div>
      {data.truncated ? (
        <p className="brain-queue-truncated rb-type-meta">
          More proposals are waiting than this view shows. Filter or decide to reach the rest.
        </p>
      ) : null}
      {previewState.kind === 'accepted' ? (
        <AcceptanceReadback state={previewState} onRetry={retryReadback} />
      ) : null}
      {selected && detachedSelection ? (
        <div className="brain-detached-review">{review(selected)}</div>
      ) : null}
      {queueFailure ? (
        <QueueNotice kind="error" failure={queueFailure} onReload={() => void queue.refetch()} />
      ) : noItems ? (
        showEmptyState ? (
          data.total === 0 ? (
            <QueueNotice kind="empty" />
          ) : filtered ? (
            <FilteredQueueEmpty
              search={search}
              group={group}
              total={data.total}
              onClear={() => {
                setSearchText('');
                setGroup('');
              }}
            />
          ) : (
            <QueueNotice kind="empty" />
          )
        ) : null
      ) : (
        <ul className="brain-list" aria-label="Proposals waiting for review">
          {items.map(item => {
            const isSelected = selected?.key === item.key;
            return (
              <Proposal
                key={item.key}
                item={item}
                busy={locked}
                selected={isSelected}
                cardOwnsDismiss={isSelected && ownsDismiss}
                failure={dismissFailures[item.key] ?? null}
                dismissing={dismissingKey === item.key}
                reason={dismissReason}
                reviewButtonRef={node => {
                  if (node) reviewButtons.current.set(item.key, node);
                  else reviewButtons.current.delete(item.key);
                }}
                onReview={openReview}
                onStartDismiss={startDismiss}
                onReasonChange={setDismissReason}
                onDismiss={runDismiss}
                onCancelDismiss={cancelDismiss}
                review={isSelected && selected && !detachedSelection ? review(selected) : undefined}
              >
                {item.content}
              </Proposal>
            );
          })}
        </ul>
      )}
    </div>
  );
}

export function BrainPanel({ canManage }: { canManage: boolean }) {
  const identity = useSessionIdentity();
  const entitlements = useEntitlements();
  const userId = identity.isSuccess ? identity.data.userId : null;
  const organizationId = entitlements.isSuccess ? entitlements.data.organization.id : null;
  const role = entitlements.isSuccess ? entitlements.data.role : undefined;
  const dataScope = brainQueueScopeKey({ userId, organizationId, role });
  const canReview = Boolean(dataScope && canManage && isAdminRole(role));
  const canSubmit = Boolean(dataScope && canSubmitBrainKnowledge(role));
  const identityPending = identity.isPending || entitlements.isPending;

  return (
    <div className="brain-panel">
      <div className="brain-heading">
        <div>
          <p className="knowledge-overline">Company Brain</p>
          <h2 className="rb-type-title">{canReview ? 'Review what your company is learning' : 'Contribute to the Company Brain'}</h2>
        </div>
      </div>
      {identityPending ? (
        <LoadingRows label="Checking Company Brain access" />
      ) : canReview ? (
        <>
          <BrainCorePackCard canManage={canReview} />
          <BrainKnowledgeStudioCard />
          <BrainKnowledgeComposer />
          <QueueView
            key={`queue:${dataScope ?? 'unavailable'}:${canReview}`}
            scopeKey={dataScope}
            canManage={canReview}
          />
          <BrainDreamingSection />
          <BrainRetirementReview />
          <MaintenanceReview />
        </>
      ) : canSubmit ? (
        <BrainKnowledgeComposer />
      ) : (
        <QueueView
          key={`queue:${dataScope ?? 'unavailable'}:${canReview}`}
          scopeKey={null}
          canManage={canReview}
        />
      )}
    </div>
  );
}
