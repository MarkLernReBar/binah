import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useRef, useState } from 'react';
import { Link, useInRouterContext } from 'react-router-dom';

import { ApiClientError } from '@/data/apiClient';
import { Banner, Button, Card, FormField, Input, Pill, Textarea } from '@/design-system';

import {
  applyBrainDreamingLinks,
  fetchBrainCorePack,
  fetchBrainPages,
  prepareBrainKnowledge,
  proposeBrainKnowledge,
  toggleBrainPageAlwaysOn,
} from './brainAdapter';
import { BRAIN_TYPE_LABELS } from './brainPageTypes';
import { oneLineSummary } from './brainProposalText';
import type {
  BrainEpistemicStatus,
  BrainKnowledgePurpose,
  BrainPageSummary,
  BrainPageType,
} from './brainContracts';
import { BRAIN_QUEUE_KEY } from './useWaitingBrainPages';

export const BRAIN_CORE_PACK_KEY = ['brain-core-pack'] as const;

function errorText(err: unknown, fallback: string): string {
  if (err instanceof ApiClientError) {
    const payload = err.payload;
    if (payload && typeof payload === 'object' && 'detail' in payload) {
      const detail = (payload as { detail?: unknown }).detail;
      if (typeof detail === 'string' && detail) return detail;
    }
    return err.message;
  }
  return err instanceof Error && err.message ? err.message : fallback;
}

function typeLabel(pageType: string): string {
  return BRAIN_TYPE_LABELS[pageType as BrainPageType] ?? pageType;
}

export function BrainCorePackCard({ canManage }: { canManage: boolean }) {
  const queryClient = useQueryClient();
  const [notice, setNotice] = useState<{ id: number; text: string } | null>(null);
  const [failure, setFailure] = useState<{ id: number; text: string } | null>(null);

  const coreQuery = useQuery({
    queryKey: BRAIN_CORE_PACK_KEY,
    queryFn: ({ signal }) => fetchBrainCorePack(signal),
    retry: false,
  });

  const toggleMutation = useMutation({
    mutationFn: ({
      slug,
      alwaysOn,
      replaceExisting,
    }: {
      slug: string;
      alwaysOn: boolean;
      replaceExisting: boolean;
    }) => toggleBrainPageAlwaysOn(slug, alwaysOn, replaceExisting),
    onSuccess: result => {
      setFailure(null);
      setNotice({
        id: Date.now(),
        text: result.always_on
          ? result.replaced_slug
            ? `Pinned "${result.slug}" to Always-On Core (replaced "${result.replaced_slug}").`
            : `Pinned "${result.slug}" to Always-On Core.`
          : `Unpinned "${result.slug}" from Always-On Core.`,
      });
      void queryClient.invalidateQueries({ queryKey: BRAIN_CORE_PACK_KEY });
      void queryClient.invalidateQueries({ queryKey: ['brain-pages'] });
    },
    onError: err => {
      setNotice(null);
      setFailure({ id: Date.now(), text: errorText(err, 'Could not update Always-On Core status.') });
    },
  });

  const applyLinksMutation = useMutation({
    mutationFn: () => applyBrainDreamingLinks(50),
    onSuccess: result => {
      setFailure(null);
      if (result.accepted_count > 0) {
        setNotice({
          id: Date.now(),
          text:
            `Applied ${result.accepted_count} nightly link update${result.accepted_count === 1 ? '' : 's'}` +
            (result.skipped_held_count > 0
              ? ` (${result.skipped_held_count} held conflict${result.skipped_held_count === 1 ? '' : 's'} kept for individual review).`
              : '.'),
        });
      } else {
        setNotice({
          id: Date.now(),
          text:
            result.skipped_held_count > 0
              ? `No unheld link updates waiting (${result.skipped_held_count} held conflict${result.skipped_held_count === 1 ? '' : 's'} require individual review).`
              : 'No pending nightly link updates to apply.',
        });
      }
      void queryClient.invalidateQueries({ queryKey: BRAIN_QUEUE_KEY });
      void queryClient.invalidateQueries({ queryKey: ['brain-dreaming-report'] });
    },
    onError: err => {
      setNotice(null);
      setFailure({ id: Date.now(), text: errorText(err, 'Could not apply nightly link updates.') });
    },
  });

  if (coreQuery.isPending) {
    return (
      <Card>
        <p className="rb-type-meta" role="status">
          Loading Always-On Brain Core…
        </p>
      </Card>
    );
  }

  if (coreQuery.isError) {
    return (
      <Card>
        <Banner
          tone="danger"
          dismissible={false}
          title="Always-On Brain Core could not be loaded"
          message={errorText(coreQuery.error, 'Try refreshing this page.')}
        />
      </Card>
    );
  }

  const data = coreQuery.data;
  const activeTypes = new Map<string, string>();
  for (const cand of data.eligible_candidates) {
    if (cand.always_on) activeTypes.set(cand.page_type, cand.slug);
  }
  const busy = toggleMutation.isPending || applyLinksMutation.isPending;

  return (
    <Card>
      <div
        style={{
          display: 'flex',
          flexDirection: 'column',
          gap: 'var(--rb-space-md)',
        }}
      >
        <div
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'flex-start',
            justifyContent: 'space-between',
            gap: 'var(--rb-space-md)',
          }}
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--rb-space-xs)' }}>
            <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 'var(--rb-space-sm)' }}>
              <h3 className="rb-type-title-sm" style={{ margin: 0 }}>
                Always-On Brain Core
              </h3>
              <Pill
                label={`${data.pages.length} pinned · ${data.token_count.toLocaleString()} / ${data.cap.toLocaleString()} tokens`}
                tone={data.pages.length > 0 ? 'accent' : 'neutral'}
              />
            </div>
            <p className="rb-type-body-sm" style={{ margin: 0, color: 'var(--rb-muted)' }}>
              Pinned pages are included in full when a connected reader requests the core pack.
            </p>
          </div>
          {canManage ? (
            <Button
              label="Apply safe nightly links"
              variant="secondary"
              size="sm"
              status={applyLinksMutation.isPending ? 'loading' : 'idle'}
              disabled={busy}
              onClick={() => applyLinksMutation.mutate()}
            />
          ) : null}
        </div>

        {notice ? (
          <Banner key={notice.id} tone="info" title="Updated Company Brain" message={notice.text} />
        ) : null}
        {failure ? (
          <Banner key={failure.id} tone="danger" title="Update refused" message={failure.text} />
        ) : null}

        {data.eligible_candidates.length === 0 ? (
          <p className="rb-type-body-sm" style={{ margin: 0, color: 'var(--rb-muted)' }}>
            Accept an ICP, Voice &amp; Rules, Positioning, Guardrail, Company Description, or Goal Summary page to pin it to the Always-On Core.
          </p>
        ) : (
          <ul
            aria-label="Eligible Always-On Core pages"
            style={{
              listStyle: 'none',
              margin: 0,
              padding: 0,
              display: 'flex',
              flexDirection: 'column',
              gap: 'var(--rb-space-xs)',
            }}
          >
            {data.eligible_candidates.map(cand => {
              const currentOwnerSlug = activeTypes.get(cand.page_type);
              const wouldReplace = Boolean(currentOwnerSlug && currentOwnerSlug !== cand.slug);
              return (
                <li
                  key={cand.page_id}
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 'var(--rb-space-sm)',
                    padding: 'var(--rb-space-sm) var(--rb-space-md)',
                    border: '1px solid var(--rb-border)',
                    borderRadius: 'var(--rb-radius-md)',
                    background: 'var(--rb-surface)',
                  }}
                >
                  <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 'var(--rb-space-sm)' }}>
                    <span className="rb-type-body-sm" style={{ fontWeight: 600 }}>
                      {cand.title}
                    </span>
                    <Pill label={typeLabel(cand.page_type)} tone="neutral" />
                    <span
                      className="rb-type-meta"
                      style={{ fontVariantNumeric: 'tabular-nums' }}
                    >
                      {cand.tokens.toLocaleString()} tokens
                    </span>
                    {cand.always_on ? <Pill label="Pinned in Core" tone="accent" /> : null}
                  </div>
                  {canManage ? (
                    <Button
                      label={
                        cand.always_on
                          ? 'Unpin'
                          : wouldReplace
                            ? 'Replace active core page'
                            : 'Pin to Core'
                      }
                      variant={cand.always_on ? 'ghost' : 'secondary'}
                      size="sm"
                      disabled={busy}
                      onClick={() =>
                        toggleMutation.mutate({
                          slug: cand.slug,
                          alwaysOn: !cand.always_on,
                          replaceExisting: wouldReplace,
                        })
                      }
                    />
                  ) : null}
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </Card>
  );
}

const SEQUENCE_CONTEXT_ACCEPT =
  '.xlsx,.csv,.tsv,.pdf,.docx,.md,.markdown,.txt,.json,.html,.vtt,.srt';

function todayLocalIso(): string {
  const now = new Date();
  const local = new Date(now.getTime() - now.getTimezoneOffset() * 60_000);
  return local.toISOString().slice(0, 10);
}

export function SequenceBrainContextCard({
  sequenceId,
}: {
  sequenceId: string | undefined;
}) {
  const queryClient = useQueryClient();
  const inRouter = useInRouterContext();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [openAdd, setOpenAdd] = useState(false);
  const [title, setTitle] = useState('');
  const [noteText, setNoteText] = useState('');
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [statusNote, setStatusNote] = useState<{ id: number; text: string } | null>(null);
  const [errorNote, setErrorNote] = useState<{ id: number; text: string } | null>(null);

  const corePack = useQuery({
    queryKey: BRAIN_CORE_PACK_KEY,
    queryFn: ({ signal }) => fetchBrainCorePack(signal),
    enabled: Boolean(sequenceId),
    retry: false,
  });

  const attachMutation = useMutation({
    mutationFn: async () => {
      const observedOn = todayLocalIso();
      const prepared = selectedFile
        ? await prepareBrainKnowledge({
            mode: 'file',
            file: selectedFile,
            observed_on: observedOn,
          })
        : await prepareBrainKnowledge({
            mode: 'paste',
            text: noteText,
            observed_on: observedOn,
          });
      const resolvedTitle = title.trim() || prepared.suggestion.title || 'Sequence context';
      const resolvedStatement =
        prepared.suggestion.statement || noteText.trim().slice(0, 500) || resolvedTitle;
      return proposeBrainKnowledge({
        approved: true,
        scope: 'shared',
        category: 'playbooks',
        folder: 'playbooks',
        title: resolvedTitle,
        statement: resolvedStatement,
        body: prepared.source.text,
        source_ref: prepared.source.source_ref,
        observed_at: observedOn,
        page_type: 'gtm-motion',
      });
    },
    onSuccess: result => {
      setErrorNote(null);
      setTitle('');
      setNoteText('');
      setSelectedFile(null);
      if (fileRef.current) fileRef.current.value = '';
      setOpenAdd(false);
      setStatusNote({
        id: Date.now(),
        text:
          result.scope === 'shared'
            ? `Proposed "${result.slug}" to Company Brain Review so this context can ground sequence proposals.`
            : `Saved "${result.title}" to your personal notes.`,
      });
      void queryClient.invalidateQueries({ queryKey: BRAIN_QUEUE_KEY });
    },
    onError: err => {
      setStatusNote(null);
      setErrorNote({ id: Date.now(), text: errorText(err, 'Could not submit sequence context.') });
    },
  });

  if (!sequenceId) return null;

  const pinnedPages = corePack.data?.pages ?? [];
  const canSubmit = Boolean(selectedFile || noteText.trim().length >= 12) && !attachMutation.isPending;

  return (
    <div
      style={{
        marginTop: 'var(--rb-space-lg)',
        paddingTop: 'var(--rb-space-lg)',
        borderTop: '1px solid var(--rb-border)',
        display: 'flex',
        flexDirection: 'column',
        gap: 'var(--rb-space-md)',
      }}
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'flex-start',
          justifyContent: 'space-between',
          gap: 'var(--rb-space-md)',
        }}
      >
        <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--rb-space-xs)' }}>
          <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 'var(--rb-space-sm)' }}>
            <p className="rb-seq-settings-eyebrow" style={{ margin: 0 }}>
              Company Brain &amp; Event Context
            </p>
            {corePack.isSuccess ? (
              <Pill
                label={`${pinnedPages.length} Always-On page${pinnedPages.length === 1 ? '' : 's'}`}
                tone={pinnedPages.length > 0 ? 'accent' : 'neutral'}
              />
            ) : null}
          </div>
          <p className="rb-seq-card-sub" style={{ margin: 0 }}>
            Proposals in this sequence inherit your organization&apos;s Always-On Company Brain rules. Upload an event PDF, Excel sheet (.xlsx), CSV, or brief note to propose campaign context for review.
          </p>
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 'var(--rb-space-sm)' }}>
          {inRouter ? (
            <Link
              to="/knowledge?view=brain"
              className="rb-type-body-sm"
              style={{ color: 'var(--rb-teal-text)', textDecoration: 'underline' }}
            >
              Open Company Brain
            </Link>
          ) : (
            <a
              href="/knowledge?view=brain"
              className="rb-type-body-sm"
              style={{ color: 'var(--rb-teal-text)', textDecoration: 'underline' }}
            >
              Open Company Brain
            </a>
          )}
          <Button
            label={openAdd ? 'Close context upload' : 'Add event file or context'}
            variant="secondary"
            size="sm"
            onClick={() => {
              setOpenAdd(prev => !prev);
              setErrorNote(null);
            }}
          />
        </div>
      </div>

      {corePack.isPending ? (
        <p className="rb-type-meta" role="status" style={{ margin: 0 }}>
          Loading Always-On Brain Core…
        </p>
      ) : corePack.isError ? (
        <Banner
          tone="warn"
          density="compact"
          dismissible={false}
          title=""
          message={errorText(corePack.error, 'Always-On Brain Core status could not be loaded.')}
        />
      ) : pinnedPages.length > 0 ? (
        <div
          aria-label="Active Always-On Brain Core pages"
          style={{ display: 'flex', flexWrap: 'wrap', gap: 'var(--rb-space-xs)' }}
        >
          {pinnedPages.map(p => (
            <Pill
              key={p.page_id}
              label={`${typeLabel(p.page_type)}: ${p.title}`}
              tone="neutral"
            />
          ))}
        </div>
      ) : null}

      {statusNote ? (
        <Banner
          key={statusNote.id}
          tone="info"
          title="Context submitted"
          message={statusNote.text}
        />
      ) : null}
      {errorNote ? (
        <Banner
          key={errorNote.id}
          tone="danger"
          title="Could not add context"
          message={errorNote.text}
        />
      ) : null}

      {openAdd ? (
        <div
          style={{
            padding: 'var(--rb-space-md)',
            border: '1px solid var(--rb-border)',
            borderRadius: 'var(--rb-radius-md)',
            background: 'var(--rb-surface)',
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--rb-space-md)',
          }}
        >
          <FormField
            label="Context title (optional)"
            helper="For example: NARPM Annual Conference Booth & Follow-Up Context"
          >
            <Input
              aria-label="Context title"
              value={title}
              onChange={e => setTitle(e.target.value)}
              placeholder="Event or sequence context title"
            />
          </FormField>

          <FormField
            label="Upload Excel (.xlsx), CSV, PDF, or Word file"
            helper="Extracts sheets and text cleanly before sending to Company Brain Review"
          >
            <Input
              ref={fileRef}
              aria-label="Upload event or sequence context file"
              type="file"
              accept={SEQUENCE_CONTEXT_ACCEPT}
              onChange={e => {
                const f = e.target.files?.[0] ?? null;
                setSelectedFile(f);
              }}
            />
          </FormField>

          {!selectedFile ? (
            <FormField
              label="Or paste event / campaign context"
              helper="At least one full sentence"
            >
              <Textarea
                aria-label="Paste event or sequence context"
                rows={3}
                value={noteText}
                onChange={e => setNoteText(e.target.value)}
                placeholder="Paste event agenda, booth offer, segment angle, or talk-track guidance…"
              />
            </FormField>
          ) : null}

          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 'var(--rb-space-sm)' }}>
            <Button
              label="Cancel"
              variant="ghost"
              size="sm"
              disabled={attachMutation.isPending}
              onClick={() => setOpenAdd(false)}
            />
            <Button
              label="Propose to Company Brain"
              size="sm"
              status={attachMutation.isPending ? 'loading' : 'idle'}
              disabled={!canSubmit}
              onClick={() => attachMutation.mutate()}
            />
          </div>
        </div>
      ) : null}
    </div>
  );
}

const EPISTEMIC_BADGE_META: Record<
  BrainEpistemicStatus,
  { label: string; tone: 'success' | 'accent' | 'warning' | 'danger' | 'neutral' }
> = {
  verified: { label: 'Verified', tone: 'success' },
  supported: { label: 'Supported', tone: 'accent' },
  learning: { label: 'Learning', tone: 'warning' },
  contested: { label: 'Contested', tone: 'danger' },
  debunked: { label: 'Debunked', tone: 'neutral' },
};

const PURPOSE_LABELS: Record<BrainKnowledgePurpose, string> = {
  resource_routing: 'Resource selection',
  copy_and_voice_rule: 'Copy & voice rule',
  domain_interpretation: 'Domain interpretation',
  operational_metric: 'Operational metric',
};

export type BrainKnowledgeTraceUnit = {
  slug: string;
  questionHeadline: string;
  distilledAnswer: string;
  epistemicStatus: BrainEpistemicStatus;
  agentRule?: string;
  purpose?: string;
  conflicts?: string[];
  sourceChips?: string[];
};

export type BrainKnowledgeTracePayload = {
  intent?: string;
  query: string;
  latencyMs?: number;
  priorRouteNote?: string;
  units: BrainKnowledgeTraceUnit[];
};

export function BrainKnowledgeTraceCard({
  label,
  trace,
  defaultExpanded = false,
}: {
  label?: string;
  trace: BrainKnowledgeTracePayload;
  defaultExpanded?: boolean;
}) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const stepLabel = label ?? `Searched Company Brain for “${trace.query}”`;

  return (
    <div
      data-testid="aria-brain-knowledge-trace-row"
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 'var(--rb-space-sm)',
        padding: 'var(--rb-space-sm) var(--rb-space-md)',
        border: '1px solid var(--rb-border)',
        borderRadius: 'var(--rb-radius-md)',
        background: 'var(--rb-surface)',
      }}
    >
      <div
        style={{
          display: 'flex',
          flexWrap: 'wrap',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 'var(--rb-space-sm)',
        }}
      >
        <div
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            gap: 'var(--rb-space-sm)',
          }}
        >
          <span className="rb-type-body-sm" style={{ fontWeight: 600 }}>
            {stepLabel}
          </span>
          <Pill label={`${trace.units.length} results`} tone="accent" />
          {trace.latencyMs !== undefined ? (
            <span
              className="rb-type-meta"
              style={{ fontVariantNumeric: 'tabular-nums', color: 'var(--rb-muted)' }}
            >
              {trace.latencyMs}ms
            </span>
          ) : null}
        </div>
        <Button
          label={expanded ? 'Hide trace' : 'Inspect retrieval'}
          variant="ghost"
          size="sm"
          aria-expanded={expanded}
          onClick={() => setExpanded(prev => !prev)}
        />
      </div>

      {expanded ? (
        <div
          data-testid="aria-step-knowledge-trace"
          role="region"
          aria-label={`${stepLabel} details`}
          style={{
            display: 'flex',
            flexDirection: 'column',
            gap: 'var(--rb-space-sm)',
          }}
        >
          {trace.intent ? (
            <p className="rb-type-body-sm" style={{ margin: 0, color: 'var(--rb-muted)' }}>
              {trace.intent}
            </p>
          ) : null}
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              alignItems: 'center',
              gap: 'var(--rb-space-xs)',
            }}
          >
            <Pill label={trace.query} tone="neutral" />
          </div>
          {trace.priorRouteNote ? (
            <p
              className="rb-type-body-sm"
              style={{
                margin: 0,
                color: 'var(--rb-teal-text)',
              }}
            >
              {trace.priorRouteNote}
            </p>
          ) : null}
          <div
            style={{
              display: 'flex',
              flexDirection: 'column',
              gap: 'var(--rb-space-xs)',
            }}
          >
            <span className="rb-type-meta" style={{ fontWeight: 600 }}>
              Knowledge {trace.units.length}
            </span>
            {trace.units.map(unit => {
              const statusMeta =
                EPISTEMIC_BADGE_META[unit.epistemicStatus] ?? EPISTEMIC_BADGE_META.supported;
              return (
                <div
                  key={unit.slug}
                  data-testid={`aria-knowledge-trace-unit-${unit.slug}`}
                  style={{
                    display: 'flex',
                    flexDirection: 'column',
                    gap: 'var(--rb-space-xs)',
                    padding: 'var(--rb-space-sm)',
                    border: '1px solid var(--rb-border)',
                    borderRadius: 'var(--rb-radius-md)',
                    background: 'var(--rb-bg)',
                  }}
                >
                  <div
                    style={{
                      display: 'flex',
                      flexWrap: 'wrap',
                      alignItems: 'center',
                      gap: 'var(--rb-space-xs)',
                    }}
                  >
                    <span className="rb-type-body-sm" style={{ fontWeight: 600 }}>
                      {unit.questionHeadline}
                    </span>
                    <Pill label={statusMeta.label} tone={statusMeta.tone} />
                    {unit.purpose ? <Pill label={unit.purpose} tone="neutral" /> : null}
                  </div>
                  <p className="rb-type-body-sm" style={{ margin: 0 }}>
                    {unit.distilledAnswer}
                  </p>
                  {unit.conflicts && unit.conflicts.length > 0 ? (
                    <p className="rb-type-meta" style={{ margin: 0, color: 'var(--rb-muted)' }}>
                      {unit.conflicts[0]}
                    </p>
                  ) : null}
                  {unit.sourceChips && unit.sourceChips.length > 0 ? (
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        gap: 'var(--rb-space-xs)',
                      }}
                    >
                      {unit.sourceChips.map(chip => (
                        <Pill key={chip} label={chip} tone="neutral" />
                      ))}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function SparklineSvg({ values }: { values: number[] }) {
  const pts = values.length > 0 ? values : [0, 0, 0, 0, 0, 0, 0];
  const width = 96;
  const height = 24;
  const maxVal = Math.max(1, ...pts);
  const stepX = pts.length > 1 ? width / (pts.length - 1) : width;
  const coords = pts
    .map((val, idx) => {
      const x = Math.round(idx * stepX * 10) / 10;
      const y = Math.round((height - 2 - (val / maxVal) * (height - 6)) * 10) / 10;
      return `${x},${y}`;
    })
    .join(' ');
  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      aria-hidden="true"
      style={{ display: 'block', flexShrink: 0 }}
    >
      <polyline
        fill="none"
        stroke="var(--rb-teal-text)"
        strokeWidth="1.5"
        points={coords}
      />
    </svg>
  );
}

function summarizeBodyPreview(body: string): string {
  return oneLineSummary(body, 160);
}

export function BrainKnowledgeStudioCard() {
  const [contestedOnly, setContestedOnly] = useState(false);

  const pagesQuery = useQuery({
    queryKey: ['brain-pages'],
    queryFn: ({ signal }) => fetchBrainPages(signal),
    retry: false,
  });

  if (pagesQuery.isPending || pagesQuery.isError) {
    return null;
  }

  const allPages: BrainPageSummary[] = pagesQuery.data;
  if (allPages.length === 0) {
    return null;
  }

  const contestedCount = allPages.filter(p => p.epistemic_status === 'contested').length;
  const learningCount = allPages.filter(p => p.epistemic_status === 'learning').length;
  const filtered = contestedOnly
    ? allPages.filter(p => p.epistemic_status === 'contested' || p.epistemic_status === 'learning')
    : allPages;

  const sorted = [...filtered].sort(
    (a, b) => (b.retrieval_count_30d ?? 0) - (a.retrieval_count_30d ?? 0)
  );
  const visibleRows = sorted.slice(0, 10);

  return (
    <Card>
      <div
        data-testid="brain-knowledge-studio-card"
        style={{
          display: 'flex',
          flexDirection: 'column',
          gap: 'var(--rb-space-md)',
        }}
      >
        <div
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 'var(--rb-space-sm)',
          }}
        >
          <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--rb-space-xs)' }}>
            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                gap: 'var(--rb-space-sm)',
              }}
            >
              <h3 className="rb-type-title-sm" style={{ margin: 0 }}>
                Knowledge Studio · Retrieval Popularity &amp; Trust Status
              </h3>
              <Pill label="Last 30 days" tone="neutral" />
              {contestedCount > 0 ? (
                <Pill label={`${contestedCount} Contested`} tone="danger" />
              ) : null}
              {learningCount > 0 ? (
                <Pill label={`${learningCount} Learning`} tone="warning" />
              ) : null}
            </div>
            <p className="rb-type-body-sm" style={{ margin: 0, color: 'var(--rb-muted)' }}>
              Shows which knowledge units Binah relies on most often and surfaces contested or unverified learnings first.
            </p>
          </div>
          <Button
            label={contestedOnly ? 'Show all knowledge' : 'Contested knowledge'}
            variant={contestedOnly ? 'primary' : 'secondary'}
            size="sm"
            onClick={() => setContestedOnly(prev => !prev)}
          />
        </div>

        {visibleRows.length === 0 ? (
          <p className="rb-type-body-sm" style={{ margin: 0, color: 'var(--rb-muted)' }}>
            No contested or unverified learning units found.
          </p>
        ) : (
          <ul
            aria-label="Knowledge Studio units by retrieval popularity"
            style={{
              listStyle: 'none',
              margin: 0,
              padding: 0,
              display: 'flex',
              flexDirection: 'column',
              gap: 'var(--rb-space-xs)',
            }}
          >
            {visibleRows.map(page => {
              const statusKey: BrainEpistemicStatus = page.epistemic_status ?? 'supported';
              const statusMeta = EPISTEMIC_BADGE_META[statusKey] ?? EPISTEMIC_BADGE_META.supported;
              const purposeLabel = page.purpose
                ? PURPOSE_LABELS[page.purpose] ?? page.purpose
                : typeLabel(page.page_type);
              const questionHeadline = page.canonical_question || page.title;
              const count30d = page.retrieval_count_30d ?? 0;
              return (
                <li
                  key={page.id}
                  data-testid={`knowledge-studio-row-${page.slug}`}
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'auto 1fr auto auto',
                    alignItems: 'center',
                    gap: 'var(--rb-space-md)',
                    padding: 'var(--rb-space-sm) var(--rb-space-md)',
                    border: '1px solid var(--rb-border)',
                    borderRadius: 'var(--rb-radius-md)',
                    background: 'var(--rb-surface)',
                  }}
                >
                  <Pill label={statusMeta.label} tone={statusMeta.tone} />
                  <div
                    style={{
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 'var(--rb-space-xs)',
                      minWidth: 0,
                    }}
                  >
                    <span className="rb-type-body-sm" style={{ fontWeight: 600 }}>
                      {questionHeadline}
                    </span>
                    <span className="rb-type-meta" style={{ color: 'var(--rb-muted)' }}>
                      {summarizeBodyPreview(page.body)}
                    </span>
                    <div
                      style={{
                        display: 'flex',
                        flexWrap: 'wrap',
                        alignItems: 'center',
                        gap: 'var(--rb-space-xs)',
                      }}
                    >
                      <Pill label={typeLabel(page.page_type)} tone="neutral" />
                    </div>
                  </div>
                  <Pill label={purposeLabel} tone="neutral" />
                  <div
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 'var(--rb-space-sm)',
                    }}
                  >
                    <span
                      className="rb-type-body-sm"
                      data-testid={`knowledge-studio-count-${page.slug}`}
                      style={{ fontVariantNumeric: 'tabular-nums', fontWeight: 600 }}
                    >
                      {count30d.toLocaleString()}
                    </span>
                    <SparklineSvg values={page.daily_sparkline_30d ?? []} />
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </Card>
  );
}
