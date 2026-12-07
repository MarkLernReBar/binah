/**
 * "Accept all": the entry button, the confirmation, the run and its receipt.
 *
 * The dialog is a UI over `startBulkAccept`; it owns no acceptance rule of its
 * own. Every item still goes through the single accept's preview + decision
 * calls, so the audit trail is a person accepting proposals one at a time, with
 * the click that started it recorded by the server as that same person.
 *
 * "All" means all: every page group — Other included — is ticked by default,
 * and one more row settles the facts waiting on accepted pages and the edits to
 * accepted pages in the same run, because that is what an admin means when they
 * press the button (owner decision, 2026-11-08: "When you accept all, it should
 * accept all outstanding unaccepted items").
 *
 * Three states, one mounted dialog: confirm -> running -> done. Escape closes
 * before the run starts and is ignored during it (Stop is the way out, and it
 * finishes the items already in flight). Nothing about the dialog can accept an
 * item the single review card could not.
 */
import { useEffect, useId, useRef, useState, type RefObject } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Button, Checkbox, Modal, ProgressBar } from '@/design-system';
import { acceptBrainProposal, fetchBrainProposalPreview, fetchBrainQueue } from './brainAdapter';
import type { BrainQueueGroup, BrainQueueQuery } from './brainContracts';
import {
  QUEUE_GROUPS,
  acceptedTotal,
  bulkAcceptDoneSentence,
  factsAndEditsCount,
  groupCount,
  selectionKey,
  startBulkAccept,
  type BulkAcceptDeps,
  type BulkAcceptPlan,
  type BulkAcceptProgress,
  type BulkAcceptResult,
  type BulkAcceptRun,
} from './brainBulkAccept';

const deps: BulkAcceptDeps = {
  fetchQueue: query => fetchBrainQueue(query),
  fetchPreview: selection => fetchBrainProposalPreview(selection),
  accept: (selection, preview) => acceptBrainProposal(selection, preview),
};

/**
 * Two facts a person must have before they click, and the only two this
 * sentence carries: it is their name on every item, and an accepted page cannot
 * be undone by deleting.
 */
const ACCEPT_SENTENCE =
  'Each item is accepted on its own and recorded under your name. Accepted pages can be retired later but not deleted.';

/**
 * What the seventh group is, derived from the filing rule this client already
 * enforces (`brainTypeGroup(type) ?? 'other'`) rather than from anything about
 * the formats inside it: N4's "Other holds older formats" nudge is gone, because
 * Other is no longer a group the dialog steers anyone away from.
 */
const OTHER_NOTE =
  'Every group is one catalog type; a page whose type is not in the catalog files under Other.';

function itemWord(count: number): string {
  return count === 1 ? 'item' : 'items';
}

function pagesWord(count: number): string {
  return count === 1 ? 'page' : 'pages';
}

/**
 * "17 pages in Market", "70 pages in Company and Other", "17 pages". It names the
 * page groups this view selects and nothing about free text: the facet counts it
 * is built from are computed before any filter, so a search cannot be claimed as
 * a match count here (see `searchNote`). Facts and page edits have their own
 * sentence, because the payload gives them as one unfiltered number.
 */
export function scopePhrase({
  group,
  groups,
  total,
}: {
  group: BrainQueueGroup | '';
  groups: readonly BrainQueueGroup[];
  total: number;
}): string {
  const names = groups
    .map(key => QUEUE_GROUPS.find(entry => entry.key === key)?.label ?? '')
    .filter(Boolean);
  const where = group
    ? ` in ${QUEUE_GROUPS.find(entry => entry.key === group)?.label ?? ''}`
    : names.length === 1
      ? ` in ${names[0]}`
      : names.length > 1
        ? ` in ${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
        : '';
  return `${total} ${pagesWord(total)}${where}`;
}

/**
 * What a search does to this control, said without inventing a count: the
 * facets are unfiltered by contract, so the only true statement is that the
 * search narrows what will be accepted, not how many items that is.
 */
export function searchNote(search: string): string | null {
  if (!search.trim()) return null;
  return `Your search “${search.trim()}” narrows that: only the items matching it are accepted.`;
}

/**
 * The reader, reached the way the reader itself reaches the review queue: by
 * dropping `view` from the query string. `reader_return` is left exactly as it
 * was, which is what makes the reader's own "return to page" control work.
 *
 * It is a separate component because `useSearchParams` needs a Router, and the
 * review panel must stay renderable in a unit test that mounts it bare. The
 * button therefore only exists in the dialog's done state.
 */
function OpenBrainButton({ buttonRef }: { buttonRef: RefObject<HTMLButtonElement | null> }) {
  const [params, setParams] = useSearchParams();
  return (
    <Button
      ref={buttonRef}
      label="Open Company Brain"
      variant="primary"
      icon="none"
      onClick={() => {
        const next = new URLSearchParams(params);
        next.delete('view');
        setParams(next, { replace: false });
      }}
    />
  );
}

type Phase =
  | { kind: 'closed' }
  | { kind: 'confirm'; checked: readonly BrainQueueGroup[]; facts: boolean }
  | { kind: 'running'; progress: BulkAcceptProgress }
  | { kind: 'done'; result: BulkAcceptResult; plan: BulkAcceptPlan };

export function BrainAcceptAll({
  facets,
  total,
  edits,
  truncated,
  search,
  group,
  disabled = false,
  onSettled,
}: {
  facets: Record<BrainQueueGroup, number>;
  /** Every pending proposal: pages + facts + edits, before any filter. */
  total: number;
  /** Edits to accepted pages this view's queue read returned (the list is capped at 200 rows). */
  edits: number;
  /** True when that read withheld rows, so `edits` is a floor rather than the count. */
  truncated: boolean;
  search: string;
  group: BrainQueueGroup | '';
  /** True while a single review is submitting: one decision path at a time. */
  disabled?: boolean;
  /** Called once a run has resolved at least one item, so the queue and counts refresh. */
  onSettled: () => void;
}) {
  // The exact remainder by the queue contract: sum(facets) + claims + edits ===
  // total, and both `total` and `facets` are computed before any filter. It is
  // therefore immune to the panel's one-round-trip `keepPreviousData` window,
  // and it is an upper bound on what a narrowed view can reach — the run reads
  // with the view's own query and the receipt reports what actually happened.
  const factsAndEdits = factsAndEditsCount(total, facets);
  const [phase, setPhase] = useState<Phase>({ kind: 'closed' });
  const [stopping, setStopping] = useState(false);
  const run = useRef<BulkAcceptRun | null>(null);
  const alive = useRef(true);
  const stopButton = useRef<HTMLButtonElement | null>(null);
  const openButton = useRef<HTMLButtonElement | null>(null);
  const groupListId = useId();
  const otherListId = useId();

  // `alive` is set on every setup, not once: React runs setup -> cleanup ->
  // setup in StrictMode, and a flag cleared by the first cleanup would leave the
  // run unable to report anything for the rest of its life.
  //
  // An item accepted before the tab closed stays accepted; the rest stays
  // waiting. Nothing is cancelled mid-decision, because a cancelled POST is an
  // unknown outcome and this control never claims one.
  useEffect(() => {
    alive.current = true;
    const started = run;
    return () => {
      alive.current = false;
      started.current?.stop();
    };
  }, []);

  useEffect(() => {
    if (phase.kind === 'running') stopButton.current?.focus();
  }, [phase.kind]);

  useEffect(() => {
    if (phase.kind === 'done') openButton.current?.focus();
  }, [phase.kind]);

  const rows = group === '' ? QUEUE_GROUPS : QUEUE_GROUPS.filter(entry => entry.key === group);
  const checked = phase.kind === 'confirm' ? phase.checked : [];
  const chosen = rows.filter(entry => checked.includes(entry.key));
  const counted = chosen.filter(entry => groupCount(facets, entry.key) > 0);
  const chosenPages = counted.reduce((sum, entry) => sum + groupCount(facets, entry.key), 0);
  const factsChecked = phase.kind === 'confirm' && phase.facts && factsAndEdits > 0;
  const chosenItems = chosenPages + (factsChecked ? factsAndEdits : 0);
  const otherInScope = rows.some(entry => entry.key === 'other');
  const note = searchNote(search);
  const scopeSentence =
    chosenPages > 0
      ? `This view: ${scopePhrase({
          group,
          groups: counted.map(entry => entry.key),
          total: chosenPages,
        })}.`
      : '';
  const includedSentence = factsChecked
    ? `${factsAndEdits} ${
        factsAndEdits === 1 ? 'new fact or page edit is' : 'new facts and page edits are'
      } included.`
    : '';

  const open = () => {
    setStopping(false);
    setPhase({
      kind: 'confirm',
      // Every group, Other included: "all outstanding" is the owner's rule, and
      // this is the only place the default lives.
      checked: rows.map(entry => entry.key),
      // The one row that settles facts and edits, ticked for the same reason.
      facts: factsAndEdits > 0,
    });
  };

  const close = () => {
    if (phase.kind === 'running') return;
    setPhase({ kind: 'closed' });
    setStopping(false);
  };

  const start = (plan: BulkAcceptPlan) => {
    setStopping(false);
    const initial: BulkAcceptProgress = {
      accepted: { pages: 0, facts: 0, edits: 0 },
      already: 0,
      failed: [],
      settled: 0,
      total: plan.total,
      stop: null,
    };
    setPhase({ kind: 'running', progress: initial });
    const started = startBulkAccept(plan, deps, progress => {
      if (alive.current) setPhase({ kind: 'running', progress });
    });
    run.current = started;
    void started.promise.then(result => {
      run.current = null;
      if (!alive.current) return;
      if (result.settled > 0) onSettled();
      setPhase({ kind: 'done', result, plan });
    });
  };

  const acceptChecked = () => {
    const inScope = factsChecked;
    start({
      groups: new Set(counted.map(entry => entry.key)),
      facts: inScope,
      edits: inScope,
      query: { q: search, group } satisfies BrainQueueQuery,
      total: chosenItems,
    });
  };

  const retryFailed = (plan: BulkAcceptPlan, result: BulkAcceptResult) => {
    start({
      groups: plan.groups,
      facts: plan.facts,
      edits: plan.edits,
      query: plan.query,
      total: result.failed.length,
      retry: result.failed,
    });
  };

  const title =
    phase.kind === 'confirm'
      ? `Accept ${chosenItems} ${itemWord(chosenItems)} into Company Brain`
      : phase.kind === 'done'
        ? acceptedTotal(phase.result.accepted) > 0
          ? `Accepted ${acceptedTotal(phase.result.accepted)} ${itemWord(
              acceptedTotal(phase.result.accepted)
            )} into Company Brain`
          : 'Nothing was accepted into Company Brain'
        : 'Accepting items into Company Brain';

  return (
    <>
      {total > 0 ? (
        <Button
          label="Accept all…"
          variant="secondary"
          icon="none"
          disabled={disabled}
          onClick={open}
        />
      ) : null}
      <Modal
        open={phase.kind !== 'closed'}
        onClose={close}
        title={title}
        width={520}
        header={<h3 className="brain-bulk-title rb-type-title-sm">{title}</h3>}
        footer={
          phase.kind === 'confirm' ? (
            <div className="brain-bulk-actions">
              <Button label="Cancel" variant="secondary" icon="none" onClick={close} />
              <Button
                label={`Accept ${chosenItems} ${itemWord(chosenItems)}`}
                variant="primary"
                icon="none"
                disabled={chosenItems === 0}
                onClick={acceptChecked}
              />
            </div>
          ) : phase.kind === 'running' ? (
            <div className="brain-bulk-actions">
              <Button
                ref={stopButton}
                label={stopping ? 'Stopping…' : 'Stop'}
                variant="secondary"
                icon="none"
                onClick={() => {
                  setStopping(true);
                  run.current?.stop();
                }}
              />
            </div>
          ) : (
            <div className="brain-bulk-actions">
              <Button label="Close" variant="secondary" icon="none" onClick={close} />
              <OpenBrainButton buttonRef={openButton} />
            </div>
          )
        }
      >
        {phase.kind === 'confirm' ? (
          <div className="brain-bulk-confirm">
            <p className="rb-type-body-sm">{ACCEPT_SENTENCE}</p>
            {scopeSentence || includedSentence ? (
              <p className="brain-bulk-scope rb-type-meta">
                {scopeSentence}
                {scopeSentence && includedSentence ? ' ' : ''}
                {includedSentence}
              </p>
            ) : null}
            {note ? <p className="brain-bulk-note rb-type-meta">{note}</p> : null}
            {factsChecked && edits > 0 ? (
              <p className="brain-bulk-note rb-type-meta">
                {truncated ? 'At least ' : ''}
                {edits} {edits === 1 ? 'edit' : 'edits'} to pages already in the Brain.
              </p>
            ) : null}
            <p className="brain-bulk-groups-label rb-type-meta" id={groupListId}>
              Pages waiting by group
            </p>
            <ul className="brain-bulk-groups" aria-labelledby={groupListId}>
              {rows.map(entry => {
                const count = groupCount(facets, entry.key);
                const isChecked = checked.includes(entry.key);
                return (
                  <li key={entry.key} className="brain-bulk-group">
                    <Checkbox
                      label={`${entry.label} · ${count} ${pagesWord(count)}`}
                      checked={isChecked}
                      disabled={count === 0}
                      onChange={next =>
                        setPhase(current =>
                          current.kind === 'confirm'
                            ? {
                                kind: 'confirm',
                                facts: current.facts,
                                checked: next
                                  ? [...current.checked, entry.key]
                                  : current.checked.filter(key => key !== entry.key),
                              }
                            : current
                        )
                      }
                    />
                  </li>
                );
              })}
            </ul>
            {otherInScope ? <p className="brain-bulk-note rb-type-meta">{OTHER_NOTE}</p> : null}
            {factsAndEdits > 0 ? (
              <>
                <p className="brain-bulk-groups-label rb-type-meta" id={otherListId}>
                  Other proposals
                </p>
                <ul className="brain-bulk-groups" aria-labelledby={otherListId}>
                  <li className="brain-bulk-group">
                    <Checkbox
                      label={`New facts and page edits: ${factsAndEdits}`}
                      description="Facts waiting on accepted pages, and edits to accepted pages"
                      checked={phase.facts}
                      onChange={next =>
                        setPhase(current =>
                          current.kind === 'confirm' ? { ...current, facts: next } : current
                        )
                      }
                    />
                  </li>
                </ul>
              </>
            ) : null}
            {chosenItems === 0 ? (
              <p className="brain-bulk-note rb-type-meta">
                Nothing is selected in this view. Clear the search or pick another group.
              </p>
            ) : null}
          </div>
        ) : phase.kind === 'running' ? (
          <div className="brain-bulk-progress">
            <div role="status" aria-live="polite">
              <p className="rb-type-title-sm">
                Accepted {acceptedTotal(phase.progress.accepted)} of {phase.progress.total}
              </p>
              {phase.progress.pauseSeconds !== undefined ? (
                <p className="rb-type-meta">
                  The server asked for a {phase.progress.pauseSeconds} second pause. The run will
                  continue.
                </p>
              ) : null}
              {phase.progress.already > 0 ? (
                <p className="rb-type-meta">
                  {phase.progress.already} {phase.progress.already === 1 ? 'was' : 'were'} already
                  handled.
                </p>
              ) : null}
              {phase.progress.failed.length > 0 ? (
                <p className="rb-type-meta">
                  {phase.progress.failed.length}{' '}
                  {phase.progress.failed.length === 1
                    ? 'item could not be accepted yet.'
                    : 'items could not be accepted yet.'}
                </p>
              ) : null}
            </div>
            <ProgressBar
              value={phase.progress.settled}
              max={Math.max(phase.progress.total, 1)}
              tone="accent"
              label={`Accepted ${acceptedTotal(phase.progress.accepted)} of ${phase.progress.total}`}
            />
            <p className="brain-bulk-note rb-type-meta">
              Stop finishes the items already being accepted and leaves the rest waiting.
            </p>
          </div>
        ) : phase.kind === 'done' ? (
          <div className="brain-bulk-done">
            <p className="rb-type-title-sm">{bulkAcceptDoneSentence(phase.result)}</p>
            {phase.result.stop ? (
              <p className="rb-type-body-sm">{phase.result.stop.message}</p>
            ) : null}
            {phase.result.failed.length > 0 ? (
              <>
                <p className="brain-bulk-note rb-type-meta">Still waiting:</p>
                <ul className="brain-bulk-failed" aria-label="Items that are still waiting">
                  {phase.result.failed.map(failure => (
                    <li key={selectionKey(failure.selection)}>
                      {failure.title}
                      <span className="rb-type-meta"> — {failure.reason}</span>
                    </li>
                  ))}
                </ul>
                <Button
                  label="Try again"
                  variant="secondary"
                  icon="none"
                  onClick={() => retryFailed(phase.plan, phase.result)}
                />
              </>
            ) : null}
          </div>
        ) : null}
      </Modal>
    </>
  );
}
