import { useEffect, useRef, useState } from 'react';
import { fetchKnowledgeWorkspace } from '@/data/organizationKnowledge';
import { z } from 'zod';
import { Button, Checkbox, Input, Textarea } from '@/design-system';
import type { CuratedPageInput } from '../brain/brainContracts';

export function CuratedPageEditor({
  pending,
  error,
  onSave,
  onCancel,
}: {
  pending: boolean;
  error: string | null;
  onSave: (input: CuratedPageInput) => void;
  onCancel: () => void;
}) {
  const [title, setTitle] = useState('');
  const [owner, setOwner] = useState('');
  const [body, setBody] = useState('## Tone\n\n## Words to use\n\n## Words to avoid\n');
  const [sources, setSources] = useState<string[]>([]);
  const [choices, setChoices] = useState<Array<{ claim_id: string; text: string }>>([]);
  const [sourceError, setSourceError] = useState('');
  const [loadingSources, setLoadingSources] = useState(false);
  const generation = useRef(0);
  useEffect(() => {
    return () => {
      generation.current += 1;
    };
  }, []);
  async function loadSources() {
    const current = generation.current;
    setLoadingSources(true);
    setSourceError('');
    try {
      const response = await fetchKnowledgeWorkspace({ sections: 'explore', pageSize: 50 });
      if (!response.claims) throw new Error('workspace read returned no claims');
      const parsed = z
        .array(z.object({ claim_id: z.string().uuid(), text: z.string().min(1) }))
        .parse(response.claims);
      if (current === generation.current) setChoices(parsed);
    } catch {
      if (current === generation.current)
        setSourceError('Sources could not be loaded. Retry before selecting a source.');
    } finally {
      if (current === generation.current) setLoadingSources(false);
    }
  }
  return (
    <form
      className="wiki-editor"
      onSubmit={event => {
        event.preventDefault();
        if (!pending && title.trim() && owner.trim() && body.trim())
          onSave({
            title: title.trim(),
            body,
            business_metadata: {
              schema_version: 1,
              type: 'voice-and-rules',
              owner: owner.trim(),
              sources,
              confidence: 'unverified',
              last_verified: null,
              review_ttl: null,
              visibility: 'org',
              supersedes: null,
            },
          });
      }}
    >
      <h2 className="rb-type-title-sm">New voice and rules page</h2>
      <p className="rb-type-body-sm">
        Propose your organization’s tone and language rules. An administrator reviews the page
        before it becomes available in the Brain.
      </p>
      <label>
        Page title
        <Input
          id="wiki-editor-title"
          value={title}
          disabled={pending}
          onChange={event => setTitle(event.currentTarget.value)}
        />
      </label>
      <label>
        Accountable person
        <Input
          value={owner}
          disabled={pending}
          onChange={event => setOwner(event.currentTarget.value)}
        />
      </label>
      <label>
        Page body
        <Textarea
          rows={14}
          value={body}
          disabled={pending}
          onChange={event => setBody(event.currentTarget.value)}
        />
      </label>
      <fieldset disabled={pending} style={{ border: 'none', padding: 0 }}>
        <legend>Sources (optional)</legend>
        <Button
          label={loadingSources ? 'Loading sources' : 'Choose sources'}
          disabled={loadingSources}
          onClick={() => void loadSources()}
        />
        {choices.map(choice => (
          <Checkbox
            key={choice.claim_id}
            label={choice.text}
            checked={sources.includes(choice.claim_id)}
            disabled={pending || (!sources.includes(choice.claim_id) && sources.length >= 10)}
            onChange={checked =>
              setSources(current =>
                checked
                  ? [...current, choice.claim_id]
                  : current.filter(id => id !== choice.claim_id)
              )
            }
          />
        ))}
        {choices.length ? (
          <p className="rb-type-meta">
            Showing up to 50 current accepted statements. Select the statements supporting these
            rules.
          </p>
        ) : (
          <p className="rb-type-meta">No sources selected.</p>
        )}
        {sourceError ? <p role="alert">{sourceError}</p> : null}
      </fieldset>
      <p className="rb-type-meta">
        Organization visibility. Verification date and review interval are not recorded. Statements
        remain unverified; approval does not verify their accuracy.
      </p>
      {error ? <p role="alert">{error}</p> : null}
      <div className="wiki-editor-actions">
        <Button label="Cancel" icon="none" variant="ghost" onClick={onCancel} disabled={pending} />
        <Button
          label="Propose page"
          icon="send"
          type="submit"
          disabled={pending || !title.trim() || !owner.trim() || !body.trim()}
          status={pending ? 'loading' : 'idle'}
        />
      </div>
    </form>
  );
}
