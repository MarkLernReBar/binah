import { Link } from 'react-router-dom';
import { CuratedPageEditor } from './CuratedPageEditor';
import { proposeCuratedPage } from '../brain/brainAdapter';
import { Button, Modal, Textarea } from '@/design-system';
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { brainDecisionFailure, restoreBrainRevision } from '../brain/brainAdapter';
import { PageProvenance } from './PageProvenance';
import { PageRoleControl } from './PageRoleControl';
import { WikiArticleEditor } from './WikiArticleEditor';
import { WikiRevisionHistory } from './WikiRevisionHistory';
import { type PageDestination, type ReaderDocument } from './companyBrainReaderState';
import {
  postWikiCorrection,
  saveWikiPage,
  submitKnowledgeNote,
  WikiCreateConflictError,
  wikiSaveErrorCopy,
  WikiStaleEditError,
} from './wikiAdapter';

export function CompanyBrainPageActions({
  document,
  canManage,
  create,
  onCreateClose,
  onOpen,
  onReload,
  onLibraryReload,
}: {
  document: ReaderDocument | null;
  canManage: boolean;
  create: boolean;
  onCreateClose: () => void;
  onOpen: (destination: PageDestination) => void;
  onReload: () => void;
  /** Reloads the library list after a change that moves a page between groups. */
  onLibraryReload?: () => void;
}) {
  const queryClient = useQueryClient();
  const [mode, setMode] = useState<'edit' | 'correction' | 'restore' | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [note, setNote] = useState('');
  const [notice, setNotice] = useState('');
  const [conflict, setConflict] = useState<{ subjectKey: string; title: string } | null>(null);
  const generation = useRef(0);
  const running = useRef(false);
  const page = document?.page;
  const complete = Boolean(page?.content_window.complete);
  const edit = page?.actions.find(action => action.action === 'article_edit');
  const restore = page?.actions.find(
    action => action.action === 'native_restore' && action.availability === 'available'
  );
  const corrections =
    page?.actions.filter(
      action => action.action === 'canonical_correction' && action.availability === 'available'
    ) ?? [];
  const body = page?.content.kind === 'authored_article' ? page.content.markdown : '';
  useEffect(
    () => () => {
      generation.current += 1;
    },
    []
  );
  async function write(operation: () => Promise<void>) {
    if (running.current) return;
    running.current = true;
    setPending(true);
    setError(null);
    setNotice('');
    const current = generation.current;
    try {
      await operation();
    } catch (error) {
      if (current !== generation.current) return;
      if (error instanceof WikiCreateConflictError) setConflict(error.existingPage);
      if (error instanceof WikiStaleEditError && page)
        setConflict({ subjectKey: page.entry.page_key, title: page.entry.title });
      setError(
        error instanceof WikiCreateConflictError
          ? 'A page already exists. Your draft is still here; nothing was overwritten.'
          : error instanceof WikiStaleEditError
            ? 'The page changed while you were editing. Your draft is still here; nothing was overwritten.'
            : wikiSaveErrorCopy(error, 'The page could not be saved.')
      );
    } finally {
      if (current === generation.current) {
        running.current = false;
        setPending(false);
      }
    }
  }
  function openPage(key: string) {
    onOpen({ kind: 'page', pageKey: key, revision: null, focusClaim: null });
  }
  async function save(next: {
    title: string;
    body: string;
    scope: 'shared' | 'personal';
    category: string;
  }) {
    const current = generation.current;
    await write(async () => {
      if (create) {
        const sent = await submitKnowledgeNote({
          title: next.title,
          body: next.body,
          scope: next.scope,
          category: next.category,
        });
        if (current !== generation.current) return;
        onCreateClose();
        setNotice(
          sent.scope === 'personal'
            ? `Saved “${sent.title}” to your private notes. Only you can read it.`
            : `Sent “${sent.title}” for review. It becomes company knowledge when an administrator accepts it in Manage › Review.`
        );
        return;
      }
      if (
        edit?.owner_receipt &&
        edit.availability === 'available' &&
        complete &&
        page?.mode === 'current'
      ) {
        await saveWikiPage(page.entry.page_key, next, {
          expectedCurrentRevision: edit.owner_receipt,
        });
        if (current !== generation.current) return;
        setMode(null);
        setNotice(`Saved “${next.title}”`);
        onReload();
      }
    });
  }
  const target = restore?.target;
  return (
    <section className="company-brain-page-actions" aria-label="Page actions">
      <PageProvenance document={document} />
      {page ? (
        <PageRoleControl
          page={page}
          canManage={canManage}
          onChanged={() => {
            onReload();
            onLibraryReload?.();
          }}
        />
      ) : null}
      {page ? (
        <div className="company-brain-actions">
          {edit ? (
            <Button
              label={page.mode === 'historical' ? 'Open current version to edit' : 'Edit page'}
              variant="secondary"
              size="sm"
              icon="none"
              disabled={!canManage || !complete || edit.availability !== 'available'}
              onClick={() => {
                if (page.mode === 'historical') {
                  openPage(page.entry.page_key);
                  return;
                }
                setMode('edit');
                setError(null);
              }}
            />
          ) : null}
          {corrections.length ? (
            <Button
              label="Suggest a correction"
              variant="secondary"
              size="sm"
              icon="none"
              disabled={!complete}
              onClick={() => {
                setMode('correction');
                setError(null);
                setNote('');
              }}
            />
          ) : null}
          {page.content.kind === 'authored_article' ? (
            <Button
              label="Compare or restore article"
              variant="secondary"
              size="sm"
              icon="none"
              disabled={!complete}
              onClick={() => {
                queryClient.removeQueries({
                  queryKey: ['knowledge-wiki-revisions', page.entry.page_key],
                });
                setHistoryOpen(true);
              }}
            />
          ) : null}
          {restore && target?.kind === 'native' && page.mode === 'historical' ? (
            <Button
              label="Restore native revision"
              variant="secondary"
              size="sm"
              icon="none"
              disabled={!complete || !canManage}
              onClick={() => {
                setMode('restore');
                setNote('');
                setError(null);
              }}
            />
          ) : null}
          {!complete && page.actions.some(action => action.availability === 'available') ? (
            <p className="rb-type-meta">
              Read the complete revision before editing, correcting, or restoring it.
            </p>
          ) : null}
        </div>
      ) : null}
      {edit && (edit.availability !== 'available' || !canManage) ? (
        <p className="rb-type-meta">
          You have read-only access to this page. Editing requires permission from its owner.
        </p>
      ) : null}
      {notice ? <p role="status">{notice}</p> : null}
      {create ? (
        <CuratedPageEditor
          pending={pending}
          error={error}
          onCancel={onCreateClose}
          onSave={input => {
            const current = generation.current;
            void write(async () => {
              await proposeCuratedPage(input);
              if (current !== generation.current) return;
              await queryClient.invalidateQueries({ queryKey: ['brain-review-queue'] });
              onCreateClose();
              setNotice(
                'Page proposed. An administrator must review it before it appears in the Brain.'
              );
            });
          }}
        />
      ) : null}
      {notice.startsWith('Page proposed.') && canManage ? (
        <Link to="?view=brain">Review proposed pages</Link>
      ) : null}
      {!create && mode === 'edit' ? (
        <WikiArticleEditor
          key={page?.entry.page_key}
          mode="edit"
          title={page?.entry.title ?? ''}
          body={body}
          pending={pending}
          error={error}
          conflict={conflict}
          onOpenConflict={
            conflict
              ? () => {
                  onCreateClose();
                  setMode(null);
                  openPage(conflict.subjectKey);
                }
              : undefined
          }
          onSave={next => void save(next)}
          onCancel={() => {
            onCreateClose();
            setMode(null);
            setError(null);
            setConflict(null);
          }}
        />
      ) : null}
      {page?.content.kind === 'authored_article' && historyOpen ? (
        <WikiRevisionHistory
          subjectKey={page.entry.page_key}
          open
          canEdit={canManage && complete}
          onClose={() => setHistoryOpen(false)}
          onRestored={article => {
            setHistoryOpen(false);
            openPage(article.subject_key);
            onReload();
          }}
        />
      ) : null}
      <Modal
        open={mode === 'correction' || mode === 'restore'}
        onClose={() => {
          if (!pending) setMode(null);
        }}
        title={mode === 'restore' ? 'Restore this native revision?' : 'Suggest a correction'}
        footer={
          <div className="company-brain-actions">
            <Button
              icon="none"
              label="Cancel"
              variant="ghost"
              disabled={pending}
              onClick={() => setMode(null)}
            />
            <Button
              icon="none"
              label={mode === 'restore' ? 'Restore this version' : 'Send correction'}
              disabled={pending || (mode === 'correction' && !note.trim())}
              onClick={() =>
                void write(async () => {
                  const current = generation.current;
                  if (!complete || !page) return;
                  if (mode === 'restore' && target?.kind === 'native' && page.entry.subject_slug) {
                    try {
                      await restoreBrainRevision(
                        page.entry.subject_slug,
                        target.version,
                        note.trim()
                      );
                    } catch (error) {
                      if (current === generation.current)
                        setError(brainDecisionFailure(error).message);
                      return;
                    }
                    if (current !== generation.current) return;
                    setMode(null);
                    openPage(page.entry.page_key);
                  } else if (mode === 'correction' && corrections.length) {
                    await postWikiCorrection(page.entry.subject_slug ?? page.entry.page_key, {
                      note: note.trim(),
                      flagged_claim:
                        page.content.kind === 'accepted_claims'
                          ? page.content.statements[0]?.text
                          : undefined,
                    });
                    if (current !== generation.current) return;
                    setMode(null);
                    setNotice('Correction submitted for review.');
                  }
                })
              }
            />
          </div>
        }
      >
        {mode === 'restore' ? (
          <p>
            This records a new revision. The owner applies it against the latest native page at
            execution; this action has no expected-current revision check.
          </p>
        ) : (
          <p>A correction is a proposal for the existing knowledge owner to review.</p>
        )}
        <label className="rb-type-body-sm">
          Reason
          <Textarea
            value={note}
            disabled={pending}
            onChange={event => setNote(event.currentTarget.value)}
          />
        </label>
        {error ? <p role="alert">{error}</p> : null}
      </Modal>
    </section>
  );
}
