/**
 * The assistant Knowledge screen: ask, read the accepted pages that answer, and
 * follow the citation back to the page.
 *
 * It exports a no-prop default component on purpose. Everything it needs is either
 * its own state or the project's session cookie, so the shell can mount it on a route
 * without threading props through a page it does not own:
 *
 *     import BinahAssistantScreen from '@/binah-assistant';
 *
 * What the screen refuses to do, because the server refuses to:
 *
 * - it never shows a proposal as knowledge. A submitted proposal is rendered as
 *   "awaiting review" with the review link, and it is never added to the citations
 *   of an answer;
 * - it never hides an empty result. "Not recorded in the Company Brain" is a result
 *   the operator needs, and it is announced like one;
 * - it never invents a citation. The citation line comes from the server, verbatim,
 *   and the link's `href` is the server's path.
 *
 * Accessibility: one labelled form per action, a polite live region for every result
 * and refusal, `aria-busy` while a call is in flight, and real links (never a click
 * handler on a `div`) for the two navigations the operator can take.
 */
import { useState, type FormEvent } from 'react';
import { Badge, Button, FormField, Input, Textarea } from '@/design-system';
import type { AssistantCitation, GroundedAnswer } from './contracts';
import { useKnowledgeAssistant, type Turn } from './useKnowledgeAssistant';
import './binah-assistant.css';

function CitationCard({
  citation,
  onReadAgain,
  busy,
}: {
  citation: AssistantCitation;
  onReadAgain: (pageId: string) => void;
  busy: boolean;
}) {
  return (
    <li className="ba-citation" data-testid="ba-citation">
      <div className="ba-citation-head">
        <a className="ba-citation-title" href={citation.path}>
          {citation.title || citation.slug}
        </a>
        {citation.evidence_kind === 'document' || !citation.claim_ids.length || !citation.source_refs.length
          ? <Badge label="Document" tone="neutral" />
          : <Badge label="Accepted" tone="success" />}
        {citation.stale ? <Badge label="Stale" tone="warning" /> : null}
      </div>
      <p className="ba-citation-snippet">
        {citation.claim_ids.length && citation.source_refs.length && citation.evidence_kind !== 'document'
          ? citation.snippet : 'Open this document to read its history. It has no current sourced claim.'}
      </p>
      {citation.facts?.length ? (
        <details>
          <summary>Source evidence ({citation.facts.length})</summary>
          <ul>{citation.facts.map(fact => (
            <li key={fact.id}>{fact.text} <code>{fact.source_ref}</code></li>
          ))}</ul>
        </details>
      ) : null}
      <p className="ba-citation-meta">
        <span>{citation.page_type || 'page'}</span>
        {citation.owner ? <span> · owned by {citation.owner}</span> : null}
        {citation.as_of ? <span> · recorded {citation.as_of.slice(0, 10)}</span> : null}
      </p>
      {citation.claim_ids.length > 0 && citation.source_refs.length > 0 && citation.evidence_kind !== 'document'
        ? <code className="ba-citation-line">{citation.citation}</code> : null}
      <Button
        type="button"
        variant="ghost"
        size="sm"
        label="Read this page again"
        status={busy ? 'loading' : 'idle'}
        onClick={() => onReadAgain(citation.page_id)}
      />
    </li>
  );
}

function AnswerBody({
  answer,
  onReadAgain,
  busy,
}: {
  answer: GroundedAnswer;
  onReadAgain: (pageId: string) => void;
  busy: boolean;
}) {
  if (answer.citations.length === 0) {
    return (
      <p className="ba-empty" data-testid="ba-empty">
        {answer.empty_content || 'Not recorded in the Company Brain.'}
      </p>
    );
  }
  return (
    <ul className="ba-citation-list">
      {answer.citations.map((citation) => (
        <CitationCard
          key={citation.page_id}
          citation={citation}
          onReadAgain={onReadAgain}
          busy={busy}
        />
      ))}
    </ul>
  );
}

function TurnBlock({
  turn,
  busy,
  onReadAgain,
  onFollowUp,
}: {
  turn: Turn;
  busy: boolean;
  onReadAgain: (turnId: number, pageId: string) => void;
  onFollowUp: (turn: Turn, message: string) => void;
}) {
  const [message, setMessage] = useState('');
  const fieldId = `ba-followup-${turn.id}`;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!message.trim()) {
      return;
    }
    onFollowUp(turn, message.trim());
    setMessage('');
  };

  return (
    <article className="ba-turn" data-testid="ba-turn">
      <h3 className="ba-question">{turn.question}</h3>
      <AnswerBody
        answer={turn.answer}
        busy={busy}
        onReadAgain={(pageId) => onReadAgain(turn.id, pageId)}
      />

      {turn.answer.citations.length > 0 ? (
        <form className="ba-followup" onSubmit={submit} aria-label="Ask about the answer above">
          <FormField
            label="Disagree, or ask where this came from"
            helper="Answered from the page the last answer cited, re-read by id. Nothing in the Brain changes."
            controlId={fieldId}
          >
            <Input
              id={fieldId}
              value={message}
              placeholder="This is wrong, or: how did you get this?"
              onChange={(event) => setMessage(event.target.value)}
            />
          </FormField>
          <Button type="submit" variant="secondary" size="sm" label="Ask about this answer" disabled={busy} />
        </form>
      ) : null}

      {turn.followUp ? (
        <section className="ba-followup-result" aria-label="Follow-up result">
          {turn.followUp.reply ? (
            <p className="ba-reply" data-testid="ba-reply">
              {turn.followUp.reply}
            </p>
          ) : null}
          {turn.followUp.pages.map((page) => (
            <div key={page.id} className="ba-page">
              <h4>{page.title || page.slug}</h4>
              {page.body ? <p className="ba-page-body">{page.body}</p> : null}
            </div>
          ))}
          <p className="ba-citation-meta">
            Read by id · receipt {turn.followUp.receipt.receipt_id.slice(0, 8)}
          </p>
        </section>
      ) : null}
    </article>
  );
}

export default function BinahAssistantScreen() {
  const assistant = useKnowledgeAssistant();
  const [question, setQuestion] = useState('');
  const [title, setTitle] = useState('');
  const [statement, setStatement] = useState('');
  const [sourceNote, setSourceNote] = useState('');
  const busy = assistant.pending !== null;

  const submitQuestion = (event: FormEvent) => {
    event.preventDefault();
    if (!question.trim()) {
      return;
    }
    void assistant.ask(question);
    setQuestion('');
  };

  const submitProposal = (event: FormEvent) => {
    event.preventDefault();
    if (!title.trim() || !statement.trim()) {
      return;
    }
    void assistant.propose({
      title: title.trim(),
      statement: statement.trim(),
      ...(sourceNote.trim() ? { sourceNote: sourceNote.trim() } : {}),
    });
    setTitle('');
    setStatement('');
    setSourceNote('');
  };

  return (
    <div className="ba-screen">
      <header className="ba-header">
        <div>
          <h1>Ask the Company Brain</h1>
          <p className="ba-lede">
            Answers cite accepted pages only. Every read leaves a receipt.
          </p>
        </div>
        {assistant.scope ? (
          <dl className="ba-limits" aria-label="Conversation limits">
            <div>
              <dt>Searches left</dt>
              <dd>
                {assistant.scope.limits.searches_per_conversation -
                  assistant.receipts.filter(receipt => ['answer', 'finder'].includes(receipt.kind) && receipt.status !== 'denied').length}
              </dd>
            </div>
            <div>
              <dt>Citations per search</dt>
              <dd>{assistant.scope.limits.citations_per_query}</dd>
            </div>
          </dl>
        ) : null}
      </header>

      {assistant.scopeError ? (
        <p className="ba-refusal" role="alert">
          {assistant.scopeError.message}
        </p>
      ) : null}

      {assistant.scope && !assistant.scope.finder.admitted ? (
        <p className="ba-note">
          The related-page finder excludes native Brain pages for this profile. {assistant.scope.finder.reason}.
        </p>
      ) : null}

      <form className="ba-ask" onSubmit={submitQuestion} aria-label="Ask a question">
        <FormField
          label="Question"
          helper="Use the words a Brain page would use."
          controlId="ba-question"
        >
          <Input
            id="ba-question"
            value={question}
            placeholder="Who is our ICP?"
            onChange={(event) => setQuestion(event.target.value)}
          />
        </FormField>
        <Button
          type="submit"
          variant="primary"
          label="Search the Brain"
          status={assistant.pending === 'query' ? 'loading' : 'idle'}
          disabled={busy}
        />
        <Button type="button" variant="secondary" label="Find related pages"
          disabled={busy || !question.trim()}
          onClick={() => { void assistant.find(question.trim()); setQuestion(''); }} />
      </form>

      {assistant.found.map(({ question: asked, result }) => (
        <section key={result.receipt.receipt_id} className="ba-turn" aria-label="Related pages">
          <h2>{asked}</h2>
          <p className="ba-note">
            {result.finder.judge.status === 'judged' ? 'Ranked by the workspace judge.' :
              `Catalog order · ${result.finder.judge.skip_reason || result.finder.judge.status}.`}
            {!result.finder.recall.complete && ` Partial search · ${result.finder.recall.stopped}.`}
          </p>
          {result.finder.entries.length ? (
            <ul className="ba-citation-list">
              {result.finder.entries.map(entry => (
                <li key={entry.subject_key} className="ba-citation">
                  <a className="ba-citation-title" href={entry.reader_path}>{entry.title}</a>
                  <p>{entry.citation ? (entry.citation.claim_ids.length && entry.citation.source_refs.length ? entry.citation.snippet : 'Document only') : entry.why_snippet}</p>
                  <span className="ba-citation-meta">{entry.kind} · {entry.epistemic_status}</span>
                </li>
              ))}
            </ul>
          ) : <p>No related pages found for this question.</p>}
        </section>
      ))}

      <p className="ba-live" role="status" aria-live="polite">
        {assistant.announcement}
      </p>

      {assistant.refusal ? (
        <div className="ba-refusal" role="alert" data-testid="ba-refusal">
          <p>{assistant.refusal.message}</p>
          {assistant.refusal.limit !== null ? (
            <p className="ba-citation-meta">
              {assistant.refusal.remaining ?? 0} of {assistant.refusal.limit} searches left in this
              conversation.
            </p>
          ) : null}
        </div>
      ) : null}

      <section className="ba-turns" aria-label="Answers in this conversation" aria-busy={busy}>
        {assistant.turns.length === 0 && assistant.found.length === 0 ? (
          <p className="ba-empty">Nothing asked yet.</p>
        ) : (
          assistant.turns.map((turn) => (
            <TurnBlock
              key={turn.id}
              turn={turn}
              busy={busy}
              onReadAgain={(turnId, pageId) => {
                void assistant.readAgain(turnId, pageId);
              }}
              onFollowUp={(target, message) => {
                void assistant.askAboutLastAnswer(target, message);
              }}
            />
          ))
        )}
      </section>

      <section className="ba-proposal" aria-label="Propose company knowledge">
        <h2>Propose knowledge</h2>
        <p className="ba-note">
          A proposal waits for an administrator. It is not cited, and it does not change the Brain.
        </p>
        <form onSubmit={submitProposal} aria-label="Propose knowledge for review">
          <FormField label="Title" controlId="ba-proposal-title">
            <Input
              id="ba-proposal-title"
              value={title}
              placeholder="Renewal discount rule"
              onChange={(event) => setTitle(event.target.value)}
            />
          </FormField>
          <FormField
            label="Statement"
            helper="The fact or rule, in one or two sentences."
            controlId="ba-proposal-statement"
          >
            <Textarea
              id="ba-proposal-statement"
              value={statement}
              rows={3}
              onChange={(event) => setStatement(event.target.value)}
            />
          </FormField>
          <FormField
            label="Where it came from"
            helper="Optional: the call, document or person."
            controlId="ba-proposal-source"
          >
            <Input
              id="ba-proposal-source"
              value={sourceNote}
              onChange={(event) => setSourceNote(event.target.value)}
            />
          </FormField>
          <Button
            type="submit"
            variant="secondary"
            label="Submit for review"
            status={assistant.pending === 'proposal' ? 'loading' : 'idle'}
            disabled={busy}
          />
        </form>
        {assistant.proposal ? (
          <div className="ba-proposed" data-testid="ba-proposed">
            <Badge label="Proposed" tone="warning" />
            <p>
              “{assistant.proposal.title}” is queued for review as {assistant.proposal.page_type}.
              Nothing is active until a person accepts it.
            </p>
            <a href={assistant.proposal.review_url}>Open the review queue</a>
          </div>
        ) : null}
      </section>

      <section className="ba-receipts" aria-label="Receipts from this conversation">
        <h2>Receipts</h2>
        {assistant.receipts.length === 0 ? (
          <p className="ba-empty">No receipts yet.</p>
        ) : (
          <ul className="ba-receipt-list">
            {assistant.receipts.map((receipt) => (
              <li key={receipt.receipt_id} className="ba-receipt">
                <code>{receipt.receipt_id.slice(0, 8)}</code>
                <span>{receipt.kind}</span>
                <span>{receipt.status}</span>
                <span>
                  {receipt.served_page_ids.length}{' '}
                  {receipt.served_page_ids.length === 1 ? 'page' : 'pages'}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

export { BinahAssistantScreen };
