import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useState } from 'react';

import { Button, Textarea } from '@/design-system';

import {
  decideMaintenanceProposal,
  fetchMaintenanceProposals,
  type MaintenanceKind,
  type MaintenanceProposal,
} from './maintenanceProposalsApi';

const KEY = ['maintenance-proposals'] as const;

const KIND_LABEL: Record<MaintenanceKind, string> = {
  retire: 'Retire',
  merge: 'Merge duplicates',
  refresh: 'Needs a fresh look',
};

const OBJECT_TYPE_LABEL: Record<string, string> = {
  brain_page: 'Brain page',
  brain_claim: 'Brain claim',
  entity: 'Entity',
  article: 'Article',
};

function formatObjectType(raw: string): string {
  const normalized = raw.trim().toLowerCase();
  if (!normalized) return 'Record';
  if (OBJECT_TYPE_LABEL[normalized]) return OBJECT_TYPE_LABEL[normalized];
  const spaced = normalized.replaceAll(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim();
  return spaced.charAt(0).toUpperCase() + spaced.slice(1);
}

function Row({ item, onDone }: { item: MaintenanceProposal; onDone: (message: string) => void }) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState<'accept' | 'reject' | null>(null);
  const [reason, setReason] = useState('');
  const decide = useMutation({
    mutationFn: (decision: 'accept' | 'reject') =>
      decideMaintenanceProposal(item.item_ref, decision, reason.trim()),
    onSuccess: async (_data, decision) => {
      onDone(
        decision === 'accept'
          ? `Retired “${item.title}”. It no longer answers questions.`
          : `Kept “${item.title}”. The suggestion is closed.`
      );
      setOpen(null);
      await queryClient.invalidateQueries({ queryKey: KEY });
    },
  });
  const error = decide.error instanceof Error ? decide.error.message : null;
  const reasonId = `maint-${item.item_ref}`;
  // Opening the form decides nothing; the reason field takes focus so the next step is plain.
  useEffect(() => {
    if (open) document.getElementById(reasonId)?.focus();
  }, [open, reasonId]);
  const confirmLabel = open === 'accept' ? 'Retire this fact' : 'Keep this fact';
  return (
    <li className="brain-proposal" data-testid="maintenance-proposal">
      <div className="brain-proposal-head">
        <strong className="rb-type-body">{item.title || item.subject}</strong>
        <span className="brain-meta rb-type-meta">
          {KIND_LABEL[item.kind]} · {formatObjectType(item.object_type)} · suggested{' '}
          {item.proposed_at.slice(0, 10)}
        </span>
      </div>
      <p className="brain-reason-text rb-type-body-sm">{item.rationale}</p>
      {open ? (
        <div className="brain-reason">
          <label className="rb-type-body-sm" htmlFor={reasonId}>
            {open === 'accept' ? 'Why retire it?' : 'Why keep it?'}
          </label>
          <p className="brain-meta rb-type-meta" id={`${reasonId}-hint`}>
            {`Add a reason, then choose ${confirmLabel} to record it.`}
          </p>
          <Textarea
            id={reasonId}
            aria-describedby={`${reasonId}-hint`}
            value={reason}
            rows={2}
            onChange={event => setReason(event.currentTarget.value)}
            placeholder="A short reason, kept with the decision."
          />
          {error ? (
            <p className="rb-type-body-sm" role="alert">
              {error}
            </p>
          ) : null}
          <div className="brain-actions">
            <Button
              icon="none"
              label={confirmLabel}
              variant={open === 'accept' ? 'danger' : 'primary'}
              size="sm"
              disabled={decide.isPending || !reason.trim()}
              onClick={() => decide.mutate(open)}
            />
            <Button
              icon="none"
              label="Cancel"
              variant="ghost"
              size="sm"
              onClick={() => setOpen(null)}
            />
          </div>
        </div>
      ) : (
        <div className="brain-actions">
          <Button
            icon="none"
            label="Accept: retire it"
            size="sm"
            disabled={!item.can_accept}
            title={
              item.can_accept
                ? undefined
                : 'A refresh needs a replacement written first. Keep it for now.'
            }
            onClick={() => setOpen('accept')}
          />
          <Button
            icon="none"
            label="Reject: keep it"
            variant="secondary"
            size="sm"
            onClick={() => setOpen('reject')}
          />
          {item.can_accept ? null : (
            <p className="brain-meta rb-type-meta" data-testid="maintenance-accept-blocked">
              A refresh needs a replacement written first. Keep it for now.
            </p>
          )}
        </div>
      )}
    </li>
  );
}

export function MaintenanceReview() {
  const [notice, setNotice] = useState<string | null>(null);
  const list = useQuery({ queryKey: KEY, queryFn: fetchMaintenanceProposals, retry: false });
  if (list.isPending) return null;
  if (list.isError) {
    return (
      <section className="brain-queue-root" aria-label="Suggested clean-up">
        <p className="rb-type-body-sm" role="alert">
          I could not load the suggested clean-up. Try again in a moment.
        </p>
        <Button
          label="Try again"
          variant="secondary"
          size="sm"
          icon="refresh"
          data-testid="maintenance-retry"
          onClick={() => void list.refetch()}
        />
      </section>
    );
  }
  return (
    <section className="brain-queue-root" aria-label="Suggested clean-up">
      <h3 className="rb-type-title-sm">Suggested clean-up</h3>
      <p className="brain-meta rb-type-meta">
        {list.data.total === 1 ? '1 open suggestion' : `${list.data.total} open suggestions`} from
        the nightly review. Retiring a fact stops Binah using it.
      </p>
      {notice ? <p role="status">{notice}</p> : null}
      <ul className="brain-list">
        {list.data.items.map(item => (
          <Row key={item.item_ref} item={item} onDone={setNotice} />
        ))}
      </ul>
    </section>
  );
}
