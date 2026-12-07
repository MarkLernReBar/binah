/**
 * WikiRevisionHistory — an article's saved revisions, newest first: who, when,
 * why, which one is live; a line diff against the live page; and Restore (which
 * writes a NEW revision, never rewrites history) behind an explicit confirm.
 * Read-only users see the history and a disabled Restore with the reason; a
 * refusal from the server (403 permission, 409 the page moved) is shown in its
 * real words and nothing is changed.
 */

import { useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Badge, Banner, Button, EmptyState, Modal, Skeleton } from '@/design-system';
import { formatInstant } from '@/lib/time/formatInstant';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import {
  fetchWikiRevisionDiff,
  fetchWikiRevisions,
  restoreWikiRevision,
  wikiReadErrorCopy,
  wikiRestoreErrorCopy,
} from './wikiAdapter';
import type { WikiArticlePayload, WikiRevisionRow } from './wikiContracts';

export const WIKI_READ_ONLY_REASON =
  'You have read-only access to this organization, so you cannot edit or restore pages.';

const REVISION_QUERY_KEY = 'knowledge-wiki-revisions';

/** `Oct 10, 2:30 AM UTC` in the display zone; never the raw value when it is not a time. */
function formatWhen(iso: string, timeZone: string | undefined): string {
  return formatInstant(iso, timeZone) || 'Time not recorded';
}

const DIFF_MARK = { equal: '  ', delete: '− ', insert: '+ ' } as const;
const DIFF_STYLE = {
  equal: { color: 'var(--rb-text)' },
  delete: { color: 'var(--rb-danger-text)', textDecoration: 'line-through' },
  insert: { color: 'var(--rb-teal-text)', fontWeight: 600 },
} as const;

export function WikiRevisionHistory({
  subjectKey,
  open,
  canEdit,
  onClose,
  onRestored,
}: {
  subjectKey: string;
  open: boolean;
  canEdit: boolean;
  onClose: () => void;
  onRestored: (article: WikiArticlePayload) => void;
}) {
  const queryClient = useQueryClient();
  const zone = useDisplayTimeZone();
  const [diffId, setDiffId] = useState<string | null>(null);
  const [confirmId, setConfirmId] = useState<string | null>(null);
  const [restoreError, setRestoreError] = useState<string | null>(null);

  const listQuery = useQuery({
    queryKey: [REVISION_QUERY_KEY, subjectKey],
    queryFn: () => fetchWikiRevisions(subjectKey),
    enabled: open,
  });
  const revisions = listQuery.data?.revisions ?? [];
  const current = revisions.find(row => row.is_current) ?? null;
  const diffTarget = revisions.find(row => row.revision_id === diffId) ?? null;

  const diffQuery = useQuery({
    queryKey: [REVISION_QUERY_KEY, subjectKey, 'diff', diffId, current?.revision_id],
    queryFn: () => fetchWikiRevisionDiff(subjectKey, diffId as string, current!.revision_id),
    enabled: open && Boolean(diffId && current && diffId !== current.revision_id),
  });

  const restoreMutation = useMutation({
    mutationFn: (row: WikiRevisionRow) =>
      restoreWikiRevision(subjectKey, row.revision_id, {
        expectedCurrentRevisionId: current!.revision_id,
        reason: `Restored revision ${row.revision_number}`,
      }),
    onSuccess: article => {
      setConfirmId(null);
      setDiffId(null);
      setRestoreError(null);
      void queryClient.invalidateQueries({ queryKey: [REVISION_QUERY_KEY, subjectKey] });
      onRestored(article);
    },
    onError: error => {
      setConfirmId(null);
      setRestoreError(wikiRestoreErrorCopy(error));
      // A 409 means the page moved: show the real current history, not the stale list.
      void queryClient.invalidateQueries({ queryKey: [REVISION_QUERY_KEY, subjectKey] });
    },
  });

  return (
    <Modal
      title="Revision history"
      subtitle="Every saved version of this page, newest first. Restoring adds a new version; nothing is erased."
      width={720}
      open={open}
      onClose={() => {
        if (!restoreMutation.isPending) onClose();
      }}
      footer={<Button label="Close" variant="ghost" onClick={onClose} disabled={restoreMutation.isPending} />}
    >
      <div data-testid="wiki-revision-history" style={{ display: 'grid', gap: 'var(--rb-space-md)' }}>
        {!canEdit ? (
          <Banner tone="info" title="Read-only" message={WIKI_READ_ONLY_REASON} />
        ) : null}
        {restoreError ? (
          <p className="rb-type-body wiki-form-error" role="alert" data-testid="wiki-restore-error">
            {restoreError}
          </p>
        ) : null}
        {listQuery.isPending ? (
          <Skeleton height={64} />
        ) : listQuery.isError ? (
          <EmptyState
            glyph="inbox"
            title="History could not be loaded"
            body={wikiReadErrorCopy(listQuery.error, 'Nothing was changed.')}
          >
            <Button label="Try again" icon="refresh" onClick={() => void listQuery.refetch()} />
          </EmptyState>
        ) : revisions.length === 0 ? (
          <EmptyState
            glyph="inbox"
            title="No saved versions yet"
            body="Save this page and its versions will be listed here."
          />
        ) : (
          <ol style={{ listStyle: 'none', margin: 0, padding: 0, display: 'grid', gap: 'var(--rb-space-sm)' }}>
            {revisions.map(row => (
              <li
                key={row.revision_id}
                data-testid="wiki-revision-row"
                style={{
                  border: '1px solid var(--rb-border)',
                  borderRadius: 'var(--rb-radius-md)',
                  padding: 'var(--rb-space-md)',
                  background: 'var(--rb-surface)',
                  display: 'grid',
                  gap: 'var(--rb-space-sm)',
                }}
              >
                <div style={{ display: 'flex', gap: 'var(--rb-space-sm)', alignItems: 'center', flexWrap: 'wrap' }}>
                  <strong className="rb-type-body">Version {row.revision_number}</strong>
                  {row.is_current ? <Badge label="Current" tone="success" /> : null}
                  <span className="rb-type-body" style={{ color: 'var(--rb-muted)' }}>
                    {row.author} · {formatWhen(row.created_at, zone)}
                  </span>
                </div>
                {row.reason ? (
                  <p className="rb-type-body" style={{ margin: 0 }}>
                    {row.reason}
                  </p>
                ) : null}
                {row.is_current ? null : (
                  <div style={{ display: 'flex', gap: 'var(--rb-space-sm)', alignItems: 'center', flexWrap: 'wrap' }}>
                    <Button
                      label={diffId === row.revision_id ? 'Hide changes' : 'See changes'}
                      aria-label={`See changes in version ${row.revision_number}`}
                      variant="secondary"
                      size="sm"
                      onClick={() => setDiffId(diffId === row.revision_id ? null : row.revision_id)}
                    />
                    {confirmId === row.revision_id ? (
                      <>
                        <span className="rb-type-body">
                          Make version {row.revision_number} the live page?
                        </span>
                        <Button
                          label="Confirm restore"
                          size="sm"
                          status={restoreMutation.isPending ? 'loading' : 'idle'}
                          onClick={() => restoreMutation.mutate(row)}
                        />
                        <Button
                          label="Cancel"
                          variant="ghost"
                          size="sm"
                          disabled={restoreMutation.isPending}
                          onClick={() => setConfirmId(null)}
                        />
                      </>
                    ) : (
                      <Button
                        label="Restore"
                        aria-label={`Restore version ${row.revision_number}`}
                        variant="secondary"
                        size="sm"
                        icon="refresh"
                        disabled={!canEdit || !current}
                        title={canEdit ? undefined : WIKI_READ_ONLY_REASON}
                        onClick={() => {
                          setRestoreError(null);
                          setConfirmId(row.revision_id);
                        }}
                      />
                    )}
                  </div>
                )}
                {diffTarget?.revision_id === row.revision_id ? (
                  diffQuery.isPending ? (
                    <Skeleton height={48} />
                  ) : diffQuery.isError ? (
                    <p className="rb-type-body wiki-form-error" role="alert">
                      {wikiReadErrorCopy(diffQuery.error, 'Nothing was changed.')}
                    </p>
                  ) : (
                    <div data-testid="wiki-revision-diff" style={{ display: 'grid', gap: 'var(--rb-space-2xs)' }}>
                      {diffQuery.data.title_changed ? (
                        <p className="rb-type-body" style={{ margin: 0 }}>
                          Title: “{diffQuery.data.from.title}” → “{diffQuery.data.to.title}”
                        </p>
                      ) : null}
                      {diffQuery.data.changed ? (
                        <pre
                          className="rb-type-body"
                          style={{ margin: 0, whiteSpace: 'pre-wrap', fontFamily: 'inherit' }}
                        >
                          {diffQuery.data.changes.map((line, index) => (
                            <span key={index} data-diff-op={line.op} style={{ display: 'block', ...DIFF_STYLE[line.op] }}>
                              {DIFF_MARK[line.op]}
                              {line.text}
                            </span>
                          ))}
                        </pre>
                      ) : (
                        <p className="rb-type-body" style={{ margin: 0 }}>
                          Same as the current page.
                        </p>
                      )}
                    </div>
                  )
                ) : null}
              </li>
            ))}
          </ol>
        )}
      </div>
    </Modal>
  );
}
