import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { Banner, Button } from '@/design-system';
import { ApiClientError } from '@/data/apiClient';
import { formatInstant } from '@/lib/time/formatInstant';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';

import { decideBrainRetirement, fetchBrainRetirements } from './brainAdapter';
import type { BrainRetirement } from './brainContracts';
import { plainClaimText, plainSourceRef } from './plainBrainText';

const RETIREMENTS_KEY = ['brain-retirements'] as const;

/** `Nov 3, 2026` in the viewer display zone; `''` for a malformed instant. */
function plainDay(iso: string, timeZone: string | undefined): string {
  return formatInstant(iso, timeZone, { withTime: false, withZoneName: false, withYear: true });
}

function messageFor(error: unknown): string {
  if (error instanceof ApiClientError) {
    const payload = error.payload;
    if (payload && typeof payload === 'object' && 'detail' in payload) {
      const detail = (payload as { detail?: unknown }).detail;
      if (typeof detail === 'string' && detail) return detail;
    }
  }
  return 'That did not go through. Nothing changed.';
}

function RetirementRow({ item }: { item: BrainRetirement }) {
  const zone = useDisplayTimeZone();
  const queryClient = useQueryClient();
  const decide = useMutation({
    mutationFn: (decision: 'retire' | 'keep') => decideBrainRetirement(item.claim_id, decision),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: RETIREMENTS_KEY });
      void queryClient.invalidateQueries({ queryKey: ['brain-review-queue'] });
    },
  });
  return (
    <li className="brain-retirement-row">
      <div className="brain-retirement-pair">
        <div>
          <span className="brain-meta rb-type-meta">Older fact, still in the Brain</span>
          <p className="rb-type-body-sm">{plainClaimText(item.text)}</p>
          <span className="brain-meta rb-type-meta">
            {plainSourceRef(item.source_ref)}
            {item.observed_at ? ` · ${plainDay(item.observed_at, zone)}` : ''}
          </span>
        </div>
        <div>
          <span className="brain-meta rb-type-meta">
            Newer fact{item.replacement.author_name ? ` from ${item.replacement.author_name}` : ''}
            {item.replacement.status === 'proposed' ? ' · waiting for review' : ' · accepted'}
          </span>
          <p className="rb-type-body-sm">{plainClaimText(item.replacement.text)}</p>
          <span className="brain-meta rb-type-meta">
            {plainSourceRef(item.replacement.source_ref)}
            {item.replacement.observed_at
              ? ` · ${plainDay(item.replacement.observed_at, zone)}`
              : ''}
          </span>
        </div>
      </div>
      {!item.can_retire ? (
        <p className="rb-type-body-sm brain-muted">
          Accept the newer fact in the queue above first. The older one stays until then, so the
          Brain is never left without either.
        </p>
      ) : null}
      {decide.isError ? (
        <p className="brain-form-error rb-type-body-sm" role="alert">
          {messageFor(decide.error)}
        </p>
      ) : null}
      <div className="brain-add-knowledge-actions">
        <Button
          label="Retire the older fact"
          variant="primary"
          size="sm"
          disabled={!item.can_retire}
          status={decide.isPending && decide.variables === 'retire' ? 'loading' : 'idle'}
          onClick={() => decide.mutate('retire')}
        />
        <Button
          label="Keep both"
          variant="ghost"
          size="sm"
          disabled={decide.isPending}
          onClick={() => decide.mutate('keep')}
        />
      </div>
    </li>
  );
}

/** Outdated facts a newer fact says it replaces. Hidden while there is nothing to decide. */
export function BrainRetirementReview() {
  const retirements = useQuery({
    queryKey: RETIREMENTS_KEY,
    queryFn: fetchBrainRetirements,
    retry: false,
  });
  if (retirements.isError) {
    return (
      <section className="brain-retirements" aria-label="Outdated facts">
        <Banner
          tone="warn"
          title="Outdated facts could not be loaded just now"
          message="The review queue above is unaffected. Reload the page to check again."
          dismissible={false}
        />
      </section>
    );
  }
  const items = retirements.data ?? [];
  if (!items.length) return null;
  return (
    <section className="brain-retirements" aria-labelledby="brain-retirements-title">
      <div>
        <h3 id="brain-retirements-title" className="rb-type-title-sm">
          Outdated facts to retire
        </h3>
        <p className="rb-type-body-sm brain-muted">
          A teammate says these newer facts replace older ones. Retiring takes the older fact out of
          answers; its source and history stay on record.
        </p>
      </div>
      <ul className="brain-retirement-list">
        {items.map(item => (
          <RetirementRow key={item.claim_id} item={item} />
        ))}
      </ul>
    </section>
  );
}
