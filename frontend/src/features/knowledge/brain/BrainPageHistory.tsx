import { Button } from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { shortDate } from '../knowledgeFormat';
import { historicalRevision, type PageDestination } from '../wiki/companyBrainReaderState';
import type { HistoryPage } from '../wiki/wikiCatalogContracts';
import { brainActorLabel } from './brainProposalReview';

export function BrainPageHistory({
  history,
  pageKey,
  busy,
  onMore,
  onOpen,
}: {
  history: HistoryPage;
  pageKey: string;
  busy: boolean;
  onMore: () => void;
  onOpen: (destination: PageDestination) => void;
}) {
  const zone = useDisplayTimeZone();
  return (
    <section className="brain-history" aria-label="Recorded revision history">
      <h2 className="rb-type-title-sm">Recorded history</h2>
      {history.scope === 'unavailable' ? (
        <p>Immutable history is not recorded for this page.</p>
      ) : (
        <>
          <ol className="brain-list">
            {history.entries.map((row, index) => {
              const revision = historicalRevision(row.revision);
              return (
                <li key={index} className="brain-proposal">
                  <p className="rb-type-body-sm">
                    {row.is_current ? 'Current recorded revision' : 'Earlier recorded revision'} ·{' '}
                    {shortDate(row.created_at, zone)} ·{' '}
                    {row.actor ? brainActorLabel(row.actor) : 'Author not recorded'}
                  </p>
                  <p className="company-brain-literal rb-type-body-sm">
                    {row.reason_preview ? row.reason_preview.text : 'No reason recorded.'}
                  </p>
                  {row.reason_preview && !row.reason_preview.complete ? (
                    <p className="rb-type-meta">Reason preview · more remains to read</p>
                  ) : null}
                  {revision ? (
                    <Button
                      label={
                        row.reason_preview && !row.reason_preview.complete
                          ? 'Read full reason'
                          : 'Open revision'
                      }
                      size="sm"
                      variant="secondary"
                      icon="none"
                      onClick={() =>
                        onOpen({
                          kind: 'page',
                          pageKey,
                          revision,
                          focusClaim:
                            revision.kind === 'accepted_claim' ? revision.revision_id : null,
                        })
                      }
                    />
                  ) : null}
                </li>
              );
            })}
          </ol>
          {!history.entries.length ? (
            <p>
              {history.pagination.complete
                ? 'No recorded revisions.'
                : 'More history remains to check.'}
            </p>
          ) : null}
          {!history.pagination.complete ? (
            <Button
              label="Load more history"
              size="sm"
              variant="secondary"
              icon="none"
              disabled={busy}
              onClick={onMore}
            />
          ) : null}
        </>
      )}
    </section>
  );
}
