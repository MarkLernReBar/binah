/**
 * The authoring half of the trainer: create a session, import authentic pairs,
 * score them with the workspace's own model, and sign the session off.
 *
 * WHY THIS PANEL EXISTS
 * The backend had session creation, pair assignment, pre-screening and approval
 * as Python helpers and HTTP routes, but the screen only ever showed what an
 * administrator could READ: recenter runs, the audit trail, and (from the
 * calibration panel) pairs someone else had already generated. In a standalone
 * workspace nothing generated them, so the trainer was permanently empty. This
 * panel is the entry point that was missing — the smallest complete path from
 * "new workspace" to "a member has a pair to decide".
 *
 * WHAT IT NEVER DOES
 * It sends no score, no prescreen status, no choice and no approval value. The
 * server refuses a body carrying one (``client_supplied_verdict``), so a client
 * that tried would be told, not silently ignored. Scores come back from the
 * pre-screen and are displayed, never supplied.
 *
 * AN EMPTY WORKSPACE IS A REAL STATE, NOT AN ERROR. If the organization has no
 * context profile yet, the only way forward is to create one, so the picker
 * carries that path instead of a dead "choose a profile" over an empty list.
 */

import { useState, type CSSProperties } from 'react';
import { Button, FormField, Input, Pill, Select } from '@/design-system';
import { ApiClientError } from '@/data/apiClient';

import { trainerRefusalReason } from './api';
import type {
  TrainerCapabilitiesView,
  TrainerJudgeView,
  TrainerPairView,
  TrainerProfileOptionView,
  TrainerSessionDetailView,
} from './adapters';
import {
  useApproveTrainerSession,
  useCreateContextProfile,
  useCreateTrainerSession,
  useImportTrainerComparisons,
  usePrescreenTrainerSession,
  useTrainerProfiles,
  useTrainerSessionDetail,
} from './useTrainer';

/** One pair being typed in, before it is imported. */
type DraftPair = {
  assignedTo: string;
  subjectA: string;
  bodyA: string;
  variantKeyA: string;
  subjectB: string;
  bodyB: string;
  variantKeyB: string;
};

const EMPTY_DRAFT: DraftPair = {
  assignedTo: '',
  subjectA: '',
  bodyA: '',
  variantKeyA: '',
  subjectB: '',
  bodyB: '',
  variantKeyB: '',
};

/**
 * The sentence to show for a refused request.
 *
 * A ``judge_unavailable`` refusal carries the provider layer's own explanation
 * ("The trainer's model is not configured (provider_settings_missing)."), which
 * is what an administrator can act on. Showing the bare reason code instead
 * would name the failure without naming the fix.
 */
function refusalText(error: unknown): string | null {
  if (error === null || error === undefined) {
    return null;
  }
  if (!(error instanceof ApiClientError)) {
    return error instanceof Error ? error.message : null;
  }
  const payload = error.payload as { judge?: { reason?: unknown } } | null;
  const judgeReason =
    payload && typeof payload.judge?.reason === 'string' ? payload.judge.reason.trim() : '';
  const reason = trainerRefusalReason(error);
  if (reason === 'judge_unavailable' && judgeReason) {
    return judgeReason;
  }
  return reason ?? error.message;
}

function slugifyProfileName(name: string): string {
  return name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 60);
}

export function TrainerAdminPanel({
  capabilities,
  judge,
  sessionId,
  onSessionCreated,
}: {
  capabilities: TrainerCapabilitiesView;
  judge: TrainerJudgeView;
  sessionId: string | null;
  onSessionCreated: (sessionId: string) => void;
}) {
  // Same cache key as the calibration panel's read, so this is a cache hit, not a
  // second request. Declared before the capability check so the hook order is
  // stable for both kinds of actor.
  const detailQuery = useTrainerSessionDetail(sessionId);
  // A member sees nothing here: the server would refuse every action below, and
  // a panel of buttons that answer 403 is worse than no panel.
  if (!capabilities.canAuthor) {
    return null;
  }
  const detail = detailQuery.data ?? null;
  return (
    <section style={panelStyle} aria-label="Session setup">
      <div style={headerStyle}>
        <h2 style={titleStyle}>Session setup</h2>
        <p style={mutedStyle}>
          Create a calibration round, add the real pairs your team should judge, score them against
          the workspace's model, then approve the session so members can start deciding.
        </p>
      </div>
      <JudgeState judge={judge} />
      <CreateSessionForm onSessionCreated={onSessionCreated} />
      {!sessionId ? (
        <div style={stateBoxStyle}>
          Select a session above to add pairs, run the pre-screen, or approve it.
        </div>
      ) : detailQuery.isLoading ? (
        <div role="status" style={stateBoxStyle}>
          Loading the session…
        </div>
      ) : detailQuery.isError || !detail ? (
        <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
          <span style={{ flex: 1 }}>This session could not be loaded for authoring.</span>
          <Button
            label="Try again"
            variant="secondary"
            size="sm"
            onClick={() => void detailQuery.refetch()}
          />
        </div>
      ) : (
        <SessionAuthoring detail={detail} capabilities={capabilities} />
      )}
    </section>
  );
}

/**
 * The provider state, stated once and in the past tense of fact.
 *
 * An unconfigured workspace is not a broken one: the model key is optional, the
 * pre-screen simply cannot run, and the sentence says which setting is missing.
 */
function JudgeState({ judge }: { judge: TrainerJudgeView }) {
  if (judge.available) {
    return (
      <div style={judgeRowStyle}>
        <Pill label="Scoring ready" tone="success" size="sm" dot />
        <span style={mutedStyle}>
          Pairs are scored by this workspace's model{judge.modelLabel ? ` (${judge.modelLabel})` : ''}.
        </span>
      </div>
    );
  }
  return (
    <div style={judgeRowStyle} role="status">
      <Pill label="No model configured" tone="warning" size="sm" dot />
      <span style={mutedStyle}>
        {judge.reason ||
          'This workspace has no model configured, so pairs cannot be scored yet.'}{' '}
        Add a provider and key for this workspace, then run the pre-screen again. Pairs stay
        pending until then.
      </span>
    </div>
  );
}

function CreateSessionForm({ onSessionCreated }: { onSessionCreated: (sessionId: string) => void }) {
  const profilesQuery = useTrainerProfiles(true);
  const createSession = useCreateTrainerSession();
  const createProfile = useCreateContextProfile();
  const [profileId, setProfileId] = useState('');
  const [target, setTarget] = useState('1');
  const [floor, setFloor] = useState('60');
  const [newProfileName, setNewProfileName] = useState('');

  const profiles: TrainerProfileOptionView[] = profilesQuery.data ?? [];
  const chosenProfileId = profileId || profiles[0]?.id || '';
  const refusal = refusalText(createSession.error) ?? refusalText(createProfile.error);

  const submit = () => {
    const targetValue = Number.parseInt(target, 10);
    const floorValue = Number.parseInt(floor, 10);
    createSession.mutate(
      {
        context_profile_id: chosenProfileId,
        target_comparisons_per_user: Number.isFinite(targetValue) ? targetValue : 1,
        prescreen_floor_score: Number.isFinite(floorValue) ? floorValue : 60,
      },
      { onSuccess: payload => onSessionCreated(payload.id) }
    );
  };

  const submitProfile = () => {
    const name = newProfileName.trim();
    if (!name) return;
    createProfile.mutate(
      { name, slug: slugifyProfileName(name), profile_type: 'general' },
      {
        onSuccess: profile => {
          setNewProfileName('');
          setProfileId(profile.id);
        },
      }
    );
  };

  if (profilesQuery.isLoading) {
    return (
      <div role="status" style={stateBoxStyle}>
        Loading context profiles…
      </div>
    );
  }

  if (profilesQuery.isError) {
    return (
      <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
        <span style={{ flex: 1 }}>Context profiles could not be loaded.</span>
        <Button
          label="Try again"
          variant="secondary"
          size="sm"
          onClick={() => void profilesQuery.refetch()}
        />
      </div>
    );
  }

  if (profiles.length === 0) {
    return (
      <div role="group" style={formStyle} aria-label="Create the first context profile">
        <p style={mutedStyle}>
          This workspace has no context profile yet, and a calibration session has to point at one.
          Create the first profile here, then choose it.
        </p>
        <FormField label="Profile name" helper="Shown to your team wherever the profile is selected.">
          <Input
            value={newProfileName}
            placeholder="Outbound messaging profile"
            onChange={event => setNewProfileName(event.target.value)}
          />
        </FormField>
        <div style={actionRowStyle}>
          <Button
            label="Create profile"
            variant="primary"
            size="sm"
            onClick={submitProfile}
            status={createProfile.isPending ? 'loading' : 'idle'}
            disabled={!newProfileName.trim()}
          />
        </div>
        {refusal ? (
          <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
            {refusal}
          </div>
        ) : null}
      </div>
    );
  }

  return (
    <div style={formStyle} aria-label="Create a calibration session">
      <div style={fieldGridStyle}>
        <FormField label="Context profile" helper="The profile this round calibrates.">
          <Select
            aria-label="Context profile"
            options={profiles.map(profile => ({
              label: profile.name,
              value: profile.id,
              hint: profile.profileType,
            }))}
            value={chosenProfileId}
            onChange={setProfileId}
          />
        </FormField>
        <FormField label="Pairs each member decides" helper="The pre-screen target per person.">
          <Input
            value={target}
            type="number"
            min="1"
            max="200"
            onChange={event => setTarget(event.target.value)}
          />
        </FormField>
        <FormField label="Pre-screen floor" helper="A candidate scoring below this is regenerated once.">
          <Input
            value={floor}
            type="number"
            min="0"
            max="100"
            onChange={event => setFloor(event.target.value)}
          />
        </FormField>
      </div>
      <div style={actionRowStyle}>
        <Button
          label="Create session"
          variant="primary"
          size="sm"
          onClick={submit}
          status={createSession.isPending ? 'loading' : 'idle'}
          disabled={!chosenProfileId}
        />
        <span style={mutedStyle}>
          The session is created in the generating state, with no pairs and no approval.
        </span>
      </div>
      {refusal ? (
        <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
          {refusal}
        </div>
      ) : null}
    </div>
  );
}

function SessionAuthoring({
  detail,
  capabilities,
}: {
  detail: TrainerSessionDetailView;
  capabilities: TrainerCapabilitiesView;
}) {
  const sessionId = detail.key;
  const importPairs = useImportTrainerComparisons(sessionId);
  const prescreen = usePrescreenTrainerSession(sessionId);
  const approve = useApproveTrainerSession(sessionId);
  const [draft, setDraft] = useState<DraftPair>(EMPTY_DRAFT);
  const [draftError, setDraftError] = useState<string | null>(null);

  const refusal =
    refusalText(importPairs.error) ??
    refusalText(prescreen.error) ??
    refusalText(approve.error);

  const setField = (field: keyof DraftPair) => (value: string) =>
    setDraft(current => ({ ...current, [field]: value }));

  const addPair = () => {
    const hasA = draft.subjectA.trim() || draft.bodyA.trim();
    const hasB = draft.subjectB.trim() || draft.bodyB.trim();
    if (!hasA || !hasB) {
      setDraftError('Both candidates need a subject or a body before the pair can be imported.');
      return;
    }
    setDraftError(null);
    importPairs.mutate(
      [
        {
          assigned_to: draft.assignedTo.trim() || undefined,
          subject_a: draft.subjectA.trim(),
          body_a: draft.bodyA.trim(),
          variant_key_a: draft.variantKeyA.trim() || undefined,
          subject_b: draft.subjectB.trim(),
          body_b: draft.bodyB.trim(),
          variant_key_b: draft.variantKeyB.trim() || undefined,
        },
      ],
      { onSuccess: () => setDraft(EMPTY_DRAFT) }
    );
  };

  return (
    <div style={sectionStyle} aria-label={`Authoring for ${detail.profileName}`}>
      <div style={pillRowStyle}>
        <strong style={nameStyle}>{detail.profileName}</strong>
        <Pill label={detail.status.label} tone={detail.status.tone} size="sm" dot />
        <Pill
          label={detail.operatorApproved ? 'Approved for review' : 'Awaiting operator approval'}
          tone={detail.operatorApproved ? 'success' : 'warning'}
          size="sm"
        />
        {detail.floorScore !== null ? (
          <span style={mutedStyle}>Floor {detail.floorScore}</span>
        ) : null}
        {detail.targetPerUser !== null ? (
          <span style={mutedStyle}>Target {detail.targetPerUser} passed pairs</span>
        ) : null}
      </div>

      <div style={metaRowStyle}>
        <span style={mutedStyle}>
          {detail.comparisonsCompleted} decided · {detail.pairs.length} imported · prescreen passed{' '}
          {detail.prescreen.passed}/{detail.prescreen.target}
        </span>
        {detail.readyForDecisions ? (
          <Pill label="Members can decide" tone="success" size="sm" />
        ) : (
          <span style={{ ...mutedStyle, color: 'var(--rb-warning-text)' }}>
            Members cannot decide anything until the session is approved and enough pairs pass the
            pre-screen.
          </span>
        )}
      </div>

      <div style={actionRowStyle}>
        <Button
          label="Run pre-screen"
          variant="secondary"
          size="sm"
          onClick={() => prescreen.mutate()}
          status={prescreen.isPending ? 'loading' : 'idle'}
          disabled={detail.pairs.length === 0}
        />
        <Button
          label={detail.operatorApproved ? 'Approved' : 'Approve for review'}
          variant="primary"
          size="sm"
          onClick={() => approve.mutate()}
          status={approve.isPending ? 'loading' : 'idle'}
          disabled={!capabilities.canApprove || detail.operatorApproved}
        />
        {prescreen.data ? (
          <span style={mutedStyle}>
            Scored {prescreen.data.prescreen_summary.passed_comparisons} passed of{' '}
            {prescreen.data.prescreen_summary.target_comparisons_per_user} targeted.
          </span>
        ) : null}
      </div>

      {refusal ? (
        <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
          {refusal}
        </div>
      ) : null}

      {detail.pairs.length > 0 ? (
        <PairTable pairs={detail.pairs} />
      ) : (
        <div style={stateBoxStyle}>
          No pairs yet. Add the first one below — the two candidates your team should compare.
        </div>
      )}

      <div style={formStyle} aria-label="Add a pair">
          <FormField
            label="Assign to"
            helper="Email of an active member. Leave empty to keep the pair yourself."
          >
            <Input
              value={draft.assignedTo}
              placeholder="member@example.test"
              onChange={event => setField('assignedTo')(event.target.value)}
            />
          </FormField>
          <div style={pairGridStyle}>
            <CandidateFields
              side="A"
              subject={draft.subjectA}
              body={draft.bodyA}
              variantKey={draft.variantKeyA}
              onSubject={setField('subjectA')}
              onBody={setField('bodyA')}
              onVariantKey={setField('variantKeyA')}
            />
            <CandidateFields
              side="B"
              subject={draft.subjectB}
              body={draft.bodyB}
              variantKey={draft.variantKeyB}
              onSubject={setField('subjectB')}
              onBody={setField('bodyB')}
              onVariantKey={setField('variantKeyB')}
            />
          </div>
          <div style={actionRowStyle}>
            <Button
              label="Add pair"
              variant="secondary"
              size="sm"
              onClick={addPair}
              status={importPairs.isPending ? 'loading' : 'idle'}
            />
            <span style={mutedStyle}>
              Neither candidate is scored here: the pre-screen does that, with this workspace's
              model.
            </span>
          </div>
        {draftError ? (
          <div role="alert" style={{ ...stateBoxStyle, color: 'var(--rb-danger-text)' }}>
            {draftError}
          </div>
        ) : null}
      </div>
    </div>
  );
}

function CandidateFields({
  side,
  subject,
  body,
  variantKey,
  onSubject,
  onBody,
  onVariantKey,
}: {
  side: 'A' | 'B';
  subject: string;
  body: string;
  variantKey: string;
  onSubject: (value: string) => void;
  onBody: (value: string) => void;
  onVariantKey: (value: string) => void;
}) {
  return (
    <div role="group" style={candidateFormStyle} aria-label={`Candidate ${side}`}>
      <strong style={candidateTitleStyle}>Candidate {side}</strong>
      <FormField label="Subject">
        <Input value={subject} onChange={event => onSubject(event.target.value)} />
      </FormField>
      <FormField label="Body">
        <textarea
          value={body}
          rows={4}
          aria-label={`Candidate ${side} body`}
          style={textareaStyle}
          onChange={event => onBody(event.target.value)}
        />
      </FormField>
      <FormField label="Weighting variant" helper="What this candidate was generated with.">
        <Input
          value={variantKey}
          placeholder="company_story_heavy"
          onChange={event => onVariantKey(event.target.value)}
        />
      </FormField>
    </div>
  );
}

function PairTable({ pairs }: { pairs: TrainerPairView[] }) {
  return (
    <div style={tableWrapStyle} aria-label="Imported pairs">
      <table style={tableStyle}>
        <thead>
          <tr>
            <th style={thStyle}>Assigned to</th>
            <th style={thStyle}>Pre-screen</th>
            <th style={thStyle}>Score A</th>
            <th style={thStyle}>Score B</th>
            <th style={thStyle}>Decision</th>
          </tr>
        </thead>
        <tbody>
          {pairs.map(pair => (
            <tr key={pair.key}>
              <td style={tdStyle}>{pair.assignee}</td>
              <td style={tdStyle}>
                <Pill label={pair.prescreen.label} tone={pair.prescreen.tone} size="sm" />
                {pair.judgeRefusal ? (
                  <span style={{ ...mutedStyle, display: 'block' }}>{pair.judgeRefusal}</span>
                ) : null}
              </td>
              <td style={tdScoreStyle}>{pair.scoreA === null ? '—' : pair.scoreA}</td>
              <td style={tdScoreStyle}>{pair.scoreB === null ? '—' : pair.scoreB}</td>
              <td style={tdStyle}>{pair.choice ? pair.choice.label : 'Undecided'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* ------------------------------------------------------------------ styles */

const panelStyle: CSSProperties = {
  background: 'var(--rb-surface)',
  borderRadius: 'var(--rb-card-radius)',
  border: '1px solid var(--rb-border)',
  boxShadow: 'var(--rb-elev-raised)',
  overflow: 'hidden',
};
const headerStyle: CSSProperties = {
  padding: 'var(--rb-space-lg) var(--rb-space-lg) var(--rb-space-md)',
  borderBottom: '1px solid var(--rb-border-soft)',
};
const titleStyle: CSSProperties = {
  fontSize: 'var(--rb-text-md)',
  lineHeight: 'var(--rb-leading-md)',
  fontWeight: 800,
  margin: '0 0 var(--rb-space-2xs)',
};
const mutedStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  color: 'var(--rb-muted)',
  margin: 0,
};
const judgeRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-sm)',
  alignItems: 'center',
  flexWrap: 'wrap',
  padding: 'var(--rb-space-md) var(--rb-space-lg)',
  borderBottom: '1px solid var(--rb-border-soft)',
  background: 'var(--rb-surface-muted)',
};
const formStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-md)',
  padding: 'var(--rb-space-lg)',
  borderBottom: '1px solid var(--rb-border-soft)',
};
const sectionStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-md)',
  padding: 'var(--rb-space-lg)',
};
const fieldGridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit,minmax(min(100%,220px),1fr))',
  gap: 'var(--rb-space-md)',
  alignItems: 'start',
};
const pairGridStyle: CSSProperties = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit,minmax(min(100%,260px),1fr))',
  gap: 'var(--rb-space-md)',
};
const candidateFormStyle: CSSProperties = {
  display: 'flex',
  flexDirection: 'column',
  gap: 'var(--rb-space-sm)',
  padding: 'var(--rb-space-md)',
  border: '1px solid var(--rb-border-soft)',
  borderRadius: 'var(--rb-radius-control)',
};
const candidateTitleStyle: CSSProperties = {
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  fontWeight: 700,
};
const textareaStyle: CSSProperties = {
  width: '100%',
  boxSizing: 'border-box',
  padding: 'var(--rb-space-sm)',
  border: '1px solid var(--rb-border)',
  borderRadius: 'var(--rb-radius-control)',
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  fontFamily: 'inherit',
  resize: 'vertical',
};
const actionRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-sm)',
  flexWrap: 'wrap',
  alignItems: 'center',
};
const metaRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-md)',
  flexWrap: 'wrap',
  alignItems: 'center',
};
const pillRowStyle: CSSProperties = {
  display: 'flex',
  gap: 'var(--rb-space-sm)',
  alignItems: 'center',
  flexWrap: 'wrap',
};
const nameStyle: CSSProperties = {
  fontSize: 'var(--rb-text-base)',
  lineHeight: 'var(--rb-leading-base)',
  fontWeight: 800,
};
const stateBoxStyle: CSSProperties = {
  display: 'flex',
  alignItems: 'center',
  gap: 'var(--rb-space-md)',
  padding: 'var(--rb-space-lg)',
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
  color: 'var(--rb-muted)',
};
const tableWrapStyle: CSSProperties = {
  overflowX: 'auto',
};
const tableStyle: CSSProperties = {
  width: '100%',
  borderCollapse: 'collapse',
  fontSize: 'var(--rb-text-sm)',
  lineHeight: 'var(--rb-leading-sm)',
};
const thStyle: CSSProperties = {
  textAlign: 'left',
  padding: 'var(--rb-space-xs) var(--rb-space-sm)',
  fontSize: 'var(--rb-text-xs)',
  fontWeight: 700,
  letterSpacing: '0.04em',
  textTransform: 'uppercase',
  color: 'var(--rb-muted)',
  borderBottom: '1px solid var(--rb-border-soft)',
};
const tdStyle: CSSProperties = {
  padding: 'var(--rb-space-sm)',
  verticalAlign: 'top',
  borderBottom: '1px solid var(--rb-surface-muted)',
  color: 'var(--rb-text-body)',
};
const tdScoreStyle: CSSProperties = {
  ...tdStyle,
  fontVariantNumeric: 'tabular-nums',
  fontWeight: 700,
  color: 'var(--rb-text)',
};
