/**
 * WikiArticleEditor — the one Edit/Save surface for `wiki_article` pages
 * (and New page). Title + markdown body, Save persists through
 * `saveWikiPage` (PUT), Cancel discards safely: nothing is written until
 * Save, so cancel is always a clean undo. Save errors surface verbatim;
 * persistence is never faked.
 */

import { useState } from 'react';
import { Button, Input, Textarea } from '@/design-system';

/** Where a new page is filed. Each category is a Brain page of its own; a page links to it. */
export const BRAIN_CATEGORIES = [
  {
    title: 'Company',
    hint: 'Mission, team, how we operate',
    prompt: 'What should Binah know about the company? Who we are, how we work, what we stand for.',
  },
  {
    title: 'Products',
    hint: 'What we sell and how it is packaged',
    prompt: 'Describe the product: what it does, who it is for, pricing and packaging.',
  },
  {
    title: 'Customers and ICP',
    hint: 'Who we sell to',
    prompt: 'Describe the customer or segment: size, role, what they care about, how we know.',
  },
  {
    title: 'Messaging and voice',
    hint: 'How we sound, what we say',
    prompt: 'Write the message or voice rule: the line, when to use it, a good and a bad example.',
  },
  {
    title: 'Objections and competitors',
    hint: 'Pushback and who else they weigh',
    prompt: 'State the objection or competitor, what buyers say, and the answer that works.',
  },
  {
    title: 'Playbooks',
    hint: 'Step-by-step plays',
    prompt: 'Write the play as steps: when to run it, what to do, what good looks like.',
  },
  {
    title: 'Client and workspace notes',
    hint: 'Belongs to one client or workspace',
    prompt: 'Name the client or workspace, then the habit, rule or decision to remember.',
  },
] as const;

export function WikiArticleEditor({
  mode,
  title,
  body,
  pending,
  error,
  conflict,
  onOpenConflict,
  onSave,
  onCancel,
}: {
  mode: 'edit' | 'create';
  title: string;
  body: string;
  pending: boolean;
  error: string | null;
  conflict?: { title: string } | null;
  onOpenConflict?: () => void;
  onSave: (next: {
    title: string;
    body: string;
    scope: 'shared' | 'personal';
    category: string;
  }) => void;
  onCancel: () => void;
}) {
  const [draftTitle, setDraftTitle] = useState(title);
  const [draftBody, setDraftBody] = useState(body);
  const [category, setCategory] = useState<string | null>(null);
  const [scope, setScope] = useState<'shared' | 'personal'>('shared');
  const canSave = draftTitle.trim().length > 0 && !pending;
  const chosen = BRAIN_CATEGORIES.find(item => item.title === category) ?? null;
  const withFiling = (text: string) =>
    chosen && !text.includes(`[[${chosen.title}]]`)
      ? `${text.trimEnd()}\n\nFiled under [[${chosen.title}]]`
      : text;

  return (
    <form
      className="wiki-editor"
      data-testid="wiki-article-editor"
      onSubmit={event => {
        event.preventDefault();
        if (canSave)
          onSave({
            title: draftTitle.trim(),
            body: mode === 'create' ? withFiling(draftBody) : draftBody,
            scope: mode === 'create' ? scope : 'shared',
            category: chosen?.title ?? '',
          });
      }}
    >
      <p className="rb-type-micro wiki-overline">{mode === 'create' ? 'New page' : 'Editing'}</p>
      {mode === 'create' ? (
        <fieldset className="wiki-category-picker" data-testid="wiki-category-picker">
          <legend className="rb-type-body-sm wiki-category-question">What are you adding?</legend>
          <div className="wiki-category-grid">
            {BRAIN_CATEGORIES.map(item => (
              <Button
                layout="unstyled"
                key={item.title}
                type="button"
                className="wiki-category-card"
                aria-pressed={category === item.title}
                disabled={pending}
                onClick={() => setCategory(category === item.title ? null : item.title)}
              >
                <span className="rb-type-body-sm wiki-category-name">{item.title}</span>
                <span className="rb-type-meta">{item.hint}</span>
              </Button>
            ))}
          </div>
        </fieldset>
      ) : null}
      <label className="rb-type-micro wiki-field-label" htmlFor="wiki-editor-title">
        Title
      </label>
      <Input
        id="wiki-editor-title"
        aria-label="Page title"
        placeholder="Page title"
        value={draftTitle}
        disabled={pending}
        onInput={event => setDraftTitle(event.currentTarget.value)}
      />
      <label className="rb-type-micro wiki-field-label" htmlFor="wiki-editor-body">
        Page
      </label>
      <Textarea
        id="wiki-editor-body"
        aria-label="Page body"
        placeholder={
          chosen?.prompt ?? 'Write in markdown. Link to existing pages with [[Page name]].'
        }
        value={draftBody}
        rows={14}
        disabled={pending}
        onChange={event => setDraftBody(event.currentTarget.value)}
      />
      {mode === 'create' ? (
        <fieldset className="wiki-category-picker" data-testid="wiki-scope-picker">
          <legend className="rb-type-body-sm wiki-category-question">Who is this for?</legend>
          <div className="wiki-category-grid">
            <Button
              layout="unstyled"
              type="button"
              className="wiki-category-card"
              aria-pressed={scope === 'shared'}
              disabled={pending}
              onClick={() => setScope('shared')}
            >
              <span className="rb-type-body-sm wiki-category-name">The whole team</span>
              <span className="rb-type-meta">
                An administrator reviews it before it becomes company knowledge.
              </span>
            </Button>
            <Button
              layout="unstyled"
              type="button"
              className="wiki-category-card"
              aria-pressed={scope === 'personal'}
              disabled={pending}
              onClick={() => setScope('personal')}
            >
              <span className="rb-type-body-sm wiki-category-name">Only me</span>
              <span className="rb-type-meta">
                Stays in your private notes. No one else can read it.
              </span>
            </Button>
          </div>
        </fieldset>
      ) : null}
      {mode === 'create' ? (
        <p className="rb-type-meta wiki-footnote" data-testid="wiki-lives-in">
          {scope === 'personal'
            ? 'Saved to your private notes. It stays private and will not appear in the shared Brain.'
            : chosen
              ? `This is a proposal until an administrator accepts it. Then it will live in ${chosen.title} › ${draftTitle.trim() || 'your new page'}, and show under ${chosen.title} in Connected pages.`
              : 'This is a proposal. An administrator reviews it, and it joins the shared Brain only once accepted. Pick what you are adding to file it where people will look.'}
        </p>
      ) : (
        <p className="rb-type-meta wiki-footnote" data-testid="wiki-edit-rule">
          You manage this Brain, so edits to an existing page publish immediately and are recorded
          under your name. People who cannot manage it cannot edit; they propose a new page.
        </p>
      )}
      <p className="rb-type-meta wiki-footnote">
        Link pages with [[Page name]] · unavailable or ambiguous links stay unresolved.
      </p>
      {error ? (
        <p className="rb-type-body wiki-form-error" role="alert" data-testid="wiki-save-error">
          {error}
        </p>
      ) : null}
      {conflict && onOpenConflict ? (
        <Button
          label={`Open “${conflict.title}”`}
          variant="secondary"
          icon="arrow-up"
          data-testid="wiki-open-conflict"
          aria-label={`Open the existing page ${conflict.title}`}
          onClick={onOpenConflict}
        />
      ) : null}
      <div className="wiki-editor-actions">
        <Button icon="none" label="Cancel" variant="ghost" onClick={onCancel} disabled={pending} />
        <Button
          label={
            pending
              ? 'Saving'
              : mode === 'create'
                ? scope === 'shared'
                  ? 'Send for review'
                  : 'Save privately'
                : 'Save page'
          }
          variant="primary"
          icon="send"
          type="submit"
          status={pending ? 'loading' : 'idle'}
          disabled={!canSave}
          aria-label={
            mode === 'create'
              ? scope === 'shared'
                ? 'Send for review'
                : 'Save privately'
              : 'Save page'
          }
        />
      </div>
    </form>
  );
}
