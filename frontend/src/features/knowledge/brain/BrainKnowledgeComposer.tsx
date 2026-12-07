import { useMutation, useQueryClient } from '@tanstack/react-query';
import { useRef, useState } from 'react';

import {
  Banner,
  Button,
  Checkbox,
  Chip,
  FormField,
  Input,
  Pill,
  Select,
  Textarea,
} from '@/design-system';
import { ApiClientError } from '@/data/apiClient';
import { useSessionIdentity } from '@/data/useSessionIdentity';
import { formatInstant } from '@/lib/time/formatInstant';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';

import {
  prepareBrainKnowledge,
  proposeBrainKnowledge,
  type BrainKnowledgeDraft,
  type BrainKnowledgeInput,
} from './brainAdapter';
import type {
  BrainKnowledgeCategory,
  BrainKnowledgePrepared,
  BrainKnowledgeResult,
  BrainPageType,
  BrainRelatedFact,
  KnowledgeSourceMode,
} from './brainContracts';
import { BRAIN_TYPE_GROUPS, BRAIN_TYPE_LABELS } from './brainPageTypes';

const CATALOG_PAGE_TYPES = (Object.keys(BRAIN_TYPE_GROUPS) as BrainPageType[]).map(key => ({
  value: key,
  label: BRAIN_TYPE_LABELS[key],
}));

const VISIBILITY_OPTIONS: { value: 'org' | 'team' | 'role' | 'private'; label: string }[] = [
  { value: 'org', label: 'Whole company (org)' },
  { value: 'team', label: 'Specific team' },
  { value: 'role', label: 'Specific role' },
  { value: 'private', label: 'Private' },
];

type CategoryOption = {
  value: BrainKnowledgeCategory;
  label: string;
  hint: string;
  folder: string;
};

export const KNOWLEDGE_CATEGORIES: CategoryOption[] = [
  {
    value: 'company',
    label: 'Company',
    hint: 'Who we are, how we work, and the facts that hold across every client.',
    folder: 'company',
  },
  {
    value: 'products',
    label: 'Products',
    hint: 'What we sell, what it does, and how it is packaged.',
    folder: 'products',
  },
  {
    value: 'customers-and-icp',
    label: 'Customers and ICP',
    hint: 'Who we serve, how they buy, and who is a poor fit.',
    folder: 'customers-and-icp',
  },
  {
    value: 'messaging-and-voice',
    label: 'Messaging and voice',
    hint: 'How we sound, what we say first, and what we never say.',
    folder: 'messaging-and-voice',
  },
  {
    value: 'objections-and-competitors',
    label: 'Objections and competitors',
    hint: 'What buyers push back on and who else they consider.',
    folder: 'objections-and-competitors',
  },
  {
    value: 'playbooks',
    label: 'Playbooks',
    hint: 'Repeatable sequences, qualification steps, and handoffs.',
    folder: 'playbooks',
  },
  {
    value: 'client-or-workspace',
    label: 'By client or workspace',
    hint: 'Knowledge that belongs to one client, not the whole company.',
    folder: 'client-or-workspace',
  },
];

const SOURCE_MODES: { value: KnowledgeSourceMode; label: string }[] = [
  { value: 'paste', label: 'Paste or type' },
  { value: 'file', label: 'Upload a file' },
  { value: 'transcript', label: 'Call transcript' },
  { value: 'page', label: 'Web page' },
];

const FILE_ACCEPT =
  '.txt,.md,.markdown,.csv,.tsv,.xlsx,.json,.html,.htm,.vtt,.srt,.docx,.pdf,.log';

function categoryLabel(value: BrainKnowledgeCategory): string {
  return KNOWLEDGE_CATEGORIES.find(option => option.value === value)?.label ?? value;
}

function folderFor(value: BrainKnowledgeCategory): string {
  return KNOWLEDGE_CATEGORIES.find(option => option.value === value)?.folder ?? value;
}

function todayIso(): string {
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60_000);
  return local.toISOString().slice(0, 10);
}

function messageFor(error: unknown, fallback: string): string {
  if (error instanceof ApiClientError) {
    const payload = error.payload;
    if (payload && typeof payload === 'object' && 'detail' in payload) {
      const detail = (payload as { detail?: unknown }).detail;
      if (typeof detail === 'string' && detail) return detail;
    }
    return error.message;
  }
  if (error instanceof Error && error.message) return error.message;
  return fallback;
}

/** `Nov 3, 2026` in the viewer display zone; `''` for a malformed instant. */
function plainDate(iso: string, timeZone: string | undefined): string {
  return formatInstant(iso, timeZone, { withTime: false, withZoneName: false, withYear: true });
}

function sizeLabel(bytes: number): string {
  return bytes < 1_000_000 ? `${Math.max(1, Math.round(bytes / 1000))} KB` : `${(bytes / 1_000_000).toFixed(1)} MB`;
}

function RelatedFacts({
  facts,
  replaceId,
  onReplace,
}: {
  facts: BrainRelatedFact[];
  replaceId: string;
  onReplace: (claimId: string) => void;
}) {
  const zone = useDisplayTimeZone();
  const duplicate = facts.find(fact => fact.relation === 'duplicate');
  const conflicting = facts.filter(fact => fact.relation === 'may_contradict');
  const related = facts.filter(fact => fact.relation === 'related');
  return (
    <>
      {duplicate ? (
        <Banner
          tone="warn"
          title={
            duplicate.status === 'proposed'
              ? 'This is already waiting for review'
              : 'The Brain already has this'
          }
          message={`“${duplicate.text}” — on “${duplicate.page_title}”. Adding it again would only duplicate it. If yours says something new, change the statement.`}
          dismissible={false}
        />
      ) : null}
      {conflicting.length > 0 ? (
        <Banner
          tone="warn"
          title={conflicting.length === 1 ? 'This may replace an older fact' : 'This may replace older facts'}
          dismissible={false}
        >
          <div className="brain-add-related">
            {conflicting.map(fact => (
              <div key={fact.claim_id} className="brain-add-related-row">
                <p className="rb-type-body-sm">
                  “{fact.text}”
                  <span className="brain-muted">
                    {' '}
                    · {fact.page_title}
                    {fact.observed_at ? ` · ${plainDate(fact.observed_at, zone)}` : ''}
                    {fact.status === 'proposed' ? ' · waiting for review' : ''}
                  </span>
                </p>
                {fact.status === 'accepted' ? (
                  <Checkbox
                    label="This replaces it"
                    description="An admin is asked to retire the old fact once this one is accepted. Until then both are kept."
                    checked={replaceId === fact.claim_id}
                    onChange={checked => onReplace(checked ? fact.claim_id : '')}
                  />
                ) : null}
              </div>
            ))}
          </div>
        </Banner>
      ) : null}
      {related.length > 0 ? (
        <p className="rb-type-body-sm brain-muted brain-add-related-note">
          Related in the Brain: {related.map(fact => `“${fact.page_title}”`).join(', ')}
        </p>
      ) : null}
    </>
  );
}

export function BrainKnowledgeComposer({ onProposed }: { onProposed?: () => void }) {
  const queryClient = useQueryClient();
  const identity = useSessionIdentity();
  const identityName =
    (identity.isSuccess && (identity.data.displayName || identity.data.fullName)) || '';
  const fileInput = useRef<HTMLInputElement>(null);

  const [open, setOpen] = useState(false);
  const [stage, setStage] = useState<'pick' | 'review'>('pick');
  const [mode, setMode] = useState<KnowledgeSourceMode>('paste');
  const [pasteText, setPasteText] = useState('');
  const [transcriptText, setTranscriptText] = useState('');
  const [callTitle, setCallTitle] = useState('');
  const [callDate, setCallDate] = useState(todayIso);
  const [pageUrl, setPageUrl] = useState('');
  const [file, setFile] = useState<File | null>(null);

  const [prepared, setPrepared] = useState<BrainKnowledgePrepared | null>(null);
  const [category, setCategory] = useState<BrainKnowledgeCategory>('company');
  const [folder, setFolder] = useState(folderFor('company'));
  const [folderTouched, setFolderTouched] = useState(false);
  const [changingPlacement, setChangingPlacement] = useState(false);
  const [title, setTitle] = useState('');
  const [statement, setStatement] = useState('');
  const [body, setBody] = useState('');
  const [sourceRef, setSourceRef] = useState('');
  const [observedAt, setObservedAt] = useState(todayIso);
  const [replaceId, setReplaceId] = useState('');
  const [pageType, setPageType] = useState<string>('');
  const [visibility, setVisibility] = useState<'org' | 'team' | 'role' | 'private'>('org');
  const [reviewTtl, setReviewTtl] = useState('');
  const [decisionRationale, setDecisionRationale] = useState('');
  const [approved, setApproved] = useState(false);
  const [sent, setSent] = useState<BrainKnowledgeResult | null>(null);
  const [sentTitle, setSentTitle] = useState('');

  const personal = prepared?.suggestion.scope === 'personal';
  const ownerName = prepared?.owner.name || identityName || 'You';

  const prepare = useMutation({
    mutationFn: (input: BrainKnowledgeInput) => prepareBrainKnowledge(input),
    onSuccess: result => {
      setPrepared(result);
      setCategory(result.suggestion.category);
      setFolder(result.suggestion.folder);
      setFolderTouched(false);
      setChangingPlacement(false);
      setTitle(result.suggestion.title);
      setStatement(result.suggestion.statement);
      setBody(result.source.text);
      setSourceRef(result.source.source_ref);
      setObservedAt(result.source.observed_on);
      setReplaceId('');
      setPageType('');
      setVisibility('org');
      setReviewTtl('');
      setDecisionRationale('');
      setApproved(false);
      setStage('review');
    },
  });

  const send = useMutation({
    mutationFn: (draft: BrainKnowledgeDraft) => proposeBrainKnowledge(draft),
    onSuccess: result => {
      setSent(result);
      setSentTitle(title.trim());
      setPasteText('');
      setTranscriptText('');
      setPageUrl('');
      setFile(null);
      setPrepared(null);
      setTitle('');
      setStatement('');
      setBody('');
      setSourceRef('');
      setObservedAt(todayIso());
      setReplaceId('');
      setPageType('');
      setVisibility('org');
      setReviewTtl('');
      setDecisionRationale('');
      setApproved(false);
      setStage('pick');
      setOpen(false);
      void queryClient.invalidateQueries({ queryKey: ['brain-review-queue'] });
      void queryClient.invalidateQueries({ queryKey: ['brain-retirements'] });
      onProposed?.();
    },
  });

  const chooseCategory = (value: BrainKnowledgeCategory) => {
    setCategory(value);
    if (!folderTouched) setFolder(folderFor(value));
  };

  const duplicate = prepared?.related.some(fact => fact.relation === 'duplicate') ?? false;
  const inputReady =
    mode === 'paste'
      ? pasteText.trim().length > 0
      : mode === 'transcript'
        ? transcriptText.trim().length > 0
        : mode === 'page'
          ? pageUrl.trim().length > 0
          : file !== null;

  const startPrepare = () => {
    if (!inputReady || prepare.isPending) return;
    if (mode === 'paste') prepare.mutate({ mode, text: pasteText });
    else if (mode === 'transcript')
      prepare.mutate({
        mode,
        text: transcriptText,
        title: callTitle.trim() || undefined,
        observed_on: callDate || undefined,
      });
    else if (mode === 'page') prepare.mutate({ mode, url: pageUrl.trim() });
    else if (file) prepare.mutate({ mode, file });
  };

  const fillMyself = () => {
    setPrepared(null);
    setCategory('company');
    setFolder(folderFor('company'));
    setFolderTouched(false);
    setTitle('');
    setStatement('');
    setBody('');
    setSourceRef('');
    setObservedAt(todayIso());
    setReplaceId('');
    setPageType('');
    setVisibility('org');
    setReviewTtl('');
    setDecisionRationale('');
    setApproved(false);
    setStage('review');
  };

  const ready = Boolean(
    title.trim() &&
      statement.trim() &&
      (personal || sourceRef.trim()) &&
      observedAt &&
      approved &&
      !duplicate
  );

  const submit = () => {
    if (!ready || send.isPending) return;
    const trimmedBody = body.trim();
    const parsedTtl = reviewTtl.trim() ? Number(reviewTtl.trim()) : undefined;
    send.mutate({
      category,
      title: title.trim(),
      statement: statement.trim(),
      body: trimmedBody,
      source_ref: sourceRef.trim(),
      observed_at: observedAt,
      folder: folder.trim(),
      approved: true,
      ...(personal ? { scope: 'personal' as const } : {}),
      ...(replaceId && !personal ? { supersedes_claim_id: replaceId } : {}),
      ...(pageType && !personal ? { page_type: pageType } : {}),
      ...(visibility !== 'org' && !personal ? { visibility } : {}),
      ...(parsedTtl && Number.isFinite(parsedTtl) && parsedTtl > 0 && !personal
        ? { review_ttl: parsedTtl }
        : {}),
      ...(decisionRationale.trim() && !personal
        ? { decision_context: { rationale: decisionRationale.trim() } }
        : {}),
      ...(trimmedBody.length > 20_000 && !personal ? { chunk_overflow: true } : {}),
    });
  };

  const startOver = () => {
    send.reset();
    prepare.reset();
    setPrepared(null);
    setStage('pick');
  };

  const close = () => {
    setOpen(false);
    startOver();
  };

  if (!open) {
    return (
      <section className="brain-add-knowledge" aria-labelledby="brain-add-knowledge-title">
        <div className="brain-add-knowledge-head">
          <div>
            <h3 id="brain-add-knowledge-title" className="rb-type-title-sm">
              Add knowledge
            </h3>
            <p className="rb-type-body-sm brain-muted">
              Bring a note, a file, a call or a web page. Binah reads it and suggests where it
              belongs; an admin reviews it before it appears in the Brain.
            </p>
          </div>
          <Button
            label="Add knowledge"
            variant="secondary"
            icon="plus"
            onClick={() => setOpen(true)}
          />
        </div>
        {sent?.scope === 'shared' ? (
          <p className="brain-add-knowledge-receipt rb-type-body-sm" role="status">
            Sent for review in {categoryLabel(sent.placement.category)}
            {folderFor(sent.placement.category) === sent.placement.folder
              ? ''
              : ` (${sent.placement.folder})`}{' '}
            as “{sentTitle || 'your proposal'}”. It is not in the Brain yet; an admin decides in the
            review queue.
            {sent.owner?.name ? ` Owner: ${sent.owner.name}.` : ''}
            {sent.replaces
              ? ` An admin will also be asked to retire the older fact “${sent.replaces.replaces_text}” once this one is accepted.`
              : ''}
          </p>
        ) : null}
        {sent?.scope === 'personal' ? (
          <p className="brain-add-knowledge-receipt rb-type-body-sm" role="status">
            Saved to your private notes as “{sentTitle || sent.title}”. It is not part of the shared
            Brain, and no one else can see it.
          </p>
        ) : null}
      </section>
    );
  }

  if (stage === 'pick') {
    return (
      <section className="brain-add-knowledge" aria-labelledby="brain-add-knowledge-title">
        <div className="brain-add-knowledge-head">
          <div>
            <h3 id="brain-add-knowledge-title" className="rb-type-title-sm">
              Add knowledge
            </h3>
            <p className="rb-type-body-sm brain-muted">
              What are you adding? Binah reads it, suggests where it should live, and you can change
              that. Nothing is shared until you approve it and an admin accepts it.
            </p>
          </div>
        </div>
        <div className="brain-add-knowledge-form">
          <div className="brain-add-sources" role="group" aria-label="What are you adding?">
            {SOURCE_MODES.map(option => (
              <Chip
                key={option.value}
                label={option.label}
                selected={mode === option.value}
                onClick={() => {
                  setMode(option.value);
                  prepare.reset();
                }}
              />
            ))}
          </div>
          {mode === 'paste' ? (
            <FormField
              label="Paste a block of text, or type one fact"
              helper="Notes, an email, a policy, a paragraph. Binah finds the key point and where it belongs."
            >
              <Textarea
                value={pasteText}
                rows={6}
                aria-label="Text to add"
                placeholder="e.g. We reply to every inbound demo request within 15 minutes during business hours."
                onChange={event => setPasteText(event.target.value)}
              />
            </FormField>
          ) : null}
          {mode === 'transcript' ? (
            <>
              <div className="brain-add-knowledge-grid">
                <FormField label="Call name" helper="Optional. It becomes part of the source.">
                  <Input
                    value={callTitle}
                    aria-label="Call name"
                    placeholder="e.g. Acme kickoff"
                    onChange={event => setCallTitle(event.target.value)}
                  />
                </FormField>
                <FormField label="Call date" helper="The day the call happened.">
                  <Input
                    type="date"
                    value={callDate}
                    aria-label="Call date"
                    onChange={event => setCallDate(event.target.value)}
                  />
                </FormField>
              </div>
              <FormField
                label="Paste the transcript"
                helper="Speaker names and timestamps are fine; Binah tidies them."
              >
                <Textarea
                  value={transcriptText}
                  rows={8}
                  aria-label="Call transcript"
                  placeholder={'Maria: What does onboarding look like?\nSam: We migrate your data in the first week…'}
                  onChange={event => setTranscriptText(event.target.value)}
                />
              </FormField>
            </>
          ) : null}
          {mode === 'page' ? (
            <FormField
              label="Web address"
              helper="Binah reads the public page for you. A page that needs a login can't be read; paste its text instead."
            >
              <Input
                value={pageUrl}
                aria-label="Web page address"
                placeholder="https://example.com/pricing"
                inputMode="url"
                onChange={event => setPageUrl(event.target.value)}
              />
            </FormField>
          ) : null}
          {mode === 'file' ? (
            <FormField
              label="Choose a file"
              helper="Text, Markdown, CSV, Excel (.xlsx), JSON, HTML, captions (.vtt, .srt), Word and PDF. Up to 2 MB."
            >
              <div className="brain-add-file">
                {/* The file picker is a native control: the design system has no file-selection primitive. */}
                <input
                  ref={fileInput}
                  type="file"
                  className="brain-visually-hidden"
                  aria-label="Knowledge file"
                  accept={FILE_ACCEPT}
                  onChange={event => setFile(event.target.files?.[0] ?? null)}
                />
                <Button
                  label={file ? 'Choose a different file' : 'Choose a file'}
                  variant="secondary"
                  icon="plus"
                  type="button"
                  onClick={() => fileInput.current?.click()}
                />
                {file ? (
                  <span className="rb-type-body-sm brain-add-file-name">
                    {file.name} · {sizeLabel(file.size)}
                  </span>
                ) : (
                  <span className="rb-type-body-sm brain-muted">No file chosen yet.</span>
                )}
              </div>
            </FormField>
          ) : null}
          {prepare.isError ? (
            <p className="brain-form-error rb-type-body-sm" role="alert">
              {messageFor(prepare.error, 'Binah could not read that. Nothing was saved.')}
            </p>
          ) : null}
          <div className="brain-add-knowledge-actions">
            <Button
              label={prepare.isPending ? 'Binah is reading it…' : 'Let Binah sort it'}
              variant="primary"
              type="button"
              disabled={!inputReady}
              status={prepare.isPending ? 'loading' : 'idle'}
              onClick={startPrepare}
            />
            <Button label="Fill it in myself" variant="ghost" type="button" onClick={fillMyself} />
            <Button label="Cancel" variant="ghost" type="button" onClick={close} />
          </div>
        </div>
      </section>
    );
  }

  const suggestion = prepared?.suggestion ?? null;
  const decision = suggestion?.category_decision;
  const judgedCategory = decision?.status === 'suggested';
  const placementLabel = `Company Brain → ${categoryLabel(category)} → ${folder || 'folder'}`;
  return (
    <section className="brain-add-knowledge" aria-labelledby="brain-add-knowledge-title">
      <div className="brain-add-knowledge-head">
        <div>
          <h3 id="brain-add-knowledge-title" className="rb-type-title-sm">
            Add knowledge
          </h3>
          <p className="rb-type-body-sm brain-muted">
            One clear statement, its source, and when you learned it. Nothing is shared until you
            approve it here and an admin accepts it.
          </p>
        </div>
      </div>
      <form
        className="brain-add-knowledge-form"
        onSubmit={event => {
          event.preventDefault();
          submit();
        }}
      >
        {prepared?.source.notes.map(note => (
          <p key={note} className="rb-type-body-sm brain-muted brain-add-note">
            {note}
          </p>
        ))}
        {personal ? (
          <Banner
            tone="brand"
            title="This one is just for you"
            message={`${suggestion?.scope_reason ?? ''} It goes to your private notes, not the shared Brain.`}
            dismissible={false}
          />
        ) : suggestion?.ambiguous ? (
          <Banner
            tone="info"
            title="Is this for everyone?"
            message={suggestion.scope_reason}
            dismissible={false}
          />
        ) : null}
        <div className="brain-add-placement" aria-label="Where it will live">
          <div className="brain-add-placement-head">
            <span className="brain-meta rb-type-meta">Where it will live</span>
            {suggestion ? (
              <Pill
                label={judgedCategory ? 'Category suggested by Jev' : suggestion.engine === 'aria' ? 'Suggested by Binah' : 'Suggested from keywords'}
                tone={judgedCategory || suggestion.engine === 'aria' ? 'accent' : 'neutral'}
                size="sm"
              />
            ) : null}
          </div>
          <p className="brain-add-placement-path rb-type-body" data-testid="placement-path">
            {placementLabel}
          </p>
          {suggestion ? (
            <p className="rb-type-body-sm brain-muted">
              {suggestion.reason}
              {decision?.status === 'review' && ' Jev could not pick one category reliably. Check the placement before saving.'}
              {decision?.status === 'unavailable' && ` Jev could not classify this source (${decision.skip_reason.replaceAll('_', ' ')}). Check the placement before saving.`}
            </p>
          ) : (
            <p className="rb-type-body-sm brain-muted">
              Pick the closest home for it. You can change this any time before you send.
            </p>
          )}
          {changingPlacement || !suggestion ? (
            <div className="brain-add-knowledge-grid">
              <FormField label="What are you adding?" helper="Pick the closest home." required>
                <Select
                  options={KNOWLEDGE_CATEGORIES.map(option => ({
                    value: option.value,
                    label: option.label,
                    hint: option.hint,
                  }))}
                  value={category}
                  onChange={value => chooseCategory(value as BrainKnowledgeCategory)}
                  aria-label="Knowledge category"
                  floating
                />
              </FormField>
              <FormField label="Folder" helper="Where inside that category it is filed.">
                <Input
                  value={folder}
                  aria-label="Folder"
                  onChange={event => {
                    setFolderTouched(true);
                    setFolder(event.target.value);
                  }}
                />
              </FormField>
              <FormField label="Page type" helper="Optional specific catalog type (27 types).">
                <Select
                  options={[
                    { value: '', label: 'Default for category' },
                    ...CATALOG_PAGE_TYPES,
                  ]}
                  value={pageType}
                  onChange={value => setPageType(value)}
                  aria-label="Catalog page type"
                  floating
                />
              </FormField>
              <FormField label="Visibility" helper="Who in the company may read this page.">
                <Select
                  options={VISIBILITY_OPTIONS}
                  value={visibility}
                  onChange={value =>
                    setVisibility(value as 'org' | 'team' | 'role' | 'private')
                  }
                  aria-label="Page visibility"
                  floating
                />
              </FormField>
              <FormField label="Review TTL (days)" helper="Optional freshness check window.">
                <Input
                  type="number"
                  value={reviewTtl}
                  aria-label="Review TTL days"
                  placeholder="e.g. 90"
                  onChange={event => setReviewTtl(event.target.value)}
                />
              </FormField>
              {pageType === 'decision' ? (
                <FormField label="Decision rationale" helper="Why this decision was made (ADR).">
                  <Input
                    value={decisionRationale}
                    aria-label="Decision rationale"
                    placeholder="Why we chose this path over the alternatives"
                    onChange={event => setDecisionRationale(event.target.value)}
                  />
                </FormField>
              ) : null}
            </div>
          ) : (
            <div>
              <Button
                label="Change where it lives"
                variant="ghost"
                size="sm"
                type="button"
                onClick={() => setChangingPlacement(true)}
              />
            </div>
          )}
        </div>
        {prepared && !personal ? (
          <RelatedFacts
            facts={prepared.related}
            replaceId={replaceId}
            onReplace={setReplaceId}
          />
        ) : null}
        <FormField label="Title" required helper="What a teammate would search for.">
          <Input
            value={title}
            aria-label="Knowledge title"
            placeholder="e.g. How we describe uptime"
            onChange={event => setTitle(event.target.value)}
          />
        </FormField>
        <FormField
          label="What should the Brain remember?"
          required
          helper={suggestion?.statement_source === 'workspace_model'
            ? 'The workspace model selected this sentence from your source. You can edit it.'
            : suggestion?.statement_source === 'source_sentence'
              ? [suggestion.fallback_reason, 'Binah selected a sentence using text rules.'].filter(Boolean).join(' ')
              : 'One statement. Facts, decisions, definitions, or preferences.'}
        >
          <Textarea
            value={statement}
            rows={3}
            aria-label="Knowledge statement"
            placeholder="e.g. We promise 99.9% uptime and credit one day of service for every hour over."
            onChange={event => setStatement(event.target.value)}
          />
        </FormField>
        <FormField
          label="Supporting detail"
          helper={
            prepared
              ? 'The text Binah read, kept with the fact so an admin can judge it without opening the source.'
              : 'Optional context, examples, or wording.'
          }
        >
          <Textarea
            value={body}
            rows={prepared ? 5 : 3}
            aria-label="Supporting detail"
            placeholder="Anything that helps an admin judge this without opening the source."
            onChange={event => setBody(event.target.value)}
          />
        </FormField>
        {!personal ? (
          <div className="brain-add-knowledge-grid">
            <FormField
              label="Source"
              required
              helper="A call, document, URL, or record. This stays attached to the fact."
            >
              <Input
                value={sourceRef}
                aria-label="Source reference"
                placeholder="call:2026-11-01:kickoff or https://…"
                onChange={event => setSourceRef(event.target.value)}
              />
            </FormField>
            <FormField label="When did you learn it?" helper="The day you learned it." required>
              <Input
                type="date"
                value={observedAt}
                aria-label="Observed date"
                onChange={event => setObservedAt(event.target.value)}
              />
            </FormField>
          </div>
        ) : null}
        <p className="brain-add-knowledge-owner rb-type-body-sm">
          <span className="brain-meta rb-type-meta">Owner</span> {ownerName} · you
        </p>
        <Checkbox
          label={
            personal
              ? 'Save this to my private notes.'
              : 'I approve saving this to the shared Brain.'
          }
          description={
            personal
              ? 'Only you can see it. It never becomes company knowledge.'
              : 'It still waits for an admin in the review queue. It never appears in answers before that.'
          }
          checked={approved}
          onChange={setApproved}
        />
        {send.isError ? (
          <p className="brain-form-error rb-type-body-sm" role="alert">
            {messageFor(send.error, 'The proposal could not be sent. Nothing was saved.')}
          </p>
        ) : null}
        <div className="brain-add-knowledge-actions">
          <Button
            label={personal ? 'Keep it for me' : 'Send for review'}
            variant="primary"
            type="submit"
            disabled={!ready}
            status={send.isPending ? 'loading' : 'idle'}
          />
          <Button label="Start over" variant="ghost" type="button" onClick={startOver} />
          <Button label="Cancel" variant="ghost" type="button" onClick={close} />
        </div>
      </form>
    </section>
  );
}
