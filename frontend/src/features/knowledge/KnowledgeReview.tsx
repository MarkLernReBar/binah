import { ApiClientError } from '@/data/apiClient';
import {
  decideKnowledgeAccessGrant,
  decideKnowledgeCandidate,
  decideKnowledgeClaim,
  decideKnowledgeIdentityReview,
  fetchKnowledgeAccessGrants,
  fetchKnowledgeCandidate,
  fetchKnowledgeCandidates,
  fetchKnowledgeClaimAudit,
  fetchKnowledgeConflicts,
  fetchKnowledgeIdentityReview,
  fetchKnowledgeIdentityReviews,
  type KnowledgeClaim,
  type KnowledgeIdentityReview,
} from '@/data/organizationKnowledge';
import { Banner, Button, EmptyState, Pill, ResearchTable, Select, Textarea } from '@/design-system';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { EvidenceList } from './KnowledgeEvidenceList';
import { humanize, shortDate, subjectLabel } from './knowledgeFormat';

import {
  errorMessage,
  KnowledgeLoading,
  KnowledgePageControls,
  PageError,
} from './KnowledgeContextComparison';
import { ReviewSection1, ReviewSection2 } from './KnowledgeReviewSections';
type ReviewKind = 'proposals' | 'conflicts' | 'identities' | 'access';

function reviewError(error: unknown): {
  message: string;
  handoff?: { href: string; label: string; action_label: string };
} {
  if (error instanceof ApiClientError && error.payload && typeof error.payload === 'object') {
    const payload = error.payload as {
      code?: string;
      detail?: string;
      handoff?: { href?: string; label?: string; action_label?: string };
    };
    if (
      payload.code === 'owner_handoff_required' &&
      payload.handoff?.href &&
      payload.handoff.label &&
      payload.handoff.action_label
    ) {
      return {
        message: 'This decision needs the registered owner.',
        handoff: payload.handoff as { href: string; label: string; action_label: string },
      };
    }
    if (payload.code === 'stale_current')
      return {
        message: 'Knowledge changed while this review was open. Reload it before deciding.',
      };
  }
  return { message: errorMessage(error) };
}

export function accessGrantError(error: unknown): string {
  if (error instanceof ApiClientError && error.payload && typeof error.payload === 'object') {
    const payload = error.payload as { code?: string; detail?: string };
    if (payload.code === 'stale_assignment') {
      return 'Access changed while this member was open. Reload access before deciding.';
    }
    if (payload.code === 'idempotency_conflict') {
      return 'This access decision no longer matches the original request. Reload access and try again.';
    }
  }
  return 'Access for this member could not be changed. Nothing was saved. Try again when the directory is available.';
}

function accessDecisionRequiresReload(error: unknown): boolean {
  if (!(error instanceof ApiClientError) || !error.payload || typeof error.payload !== 'object') {
    return false;
  }
  const payload = error.payload as { code?: string };
  return payload.code === 'stale_assignment' || payload.code === 'idempotency_conflict';
}

function useKnowledgeReview({
  selectedCandidateId,
  selectedClaim,
  selectedClaimId,
  selectedIdentityReviewId,
  canManage,
  waitingBrainPages,
  onReviewBrainPages,
  onSelectCandidate,
  onSelectClaim,
  onSelectIdentityReview,
}: {
  selectedCandidateId?: string;
  selectedClaim?: KnowledgeClaim;
  selectedClaimId?: string;
  selectedIdentityReviewId?: string;
  canManage: boolean;
  /** Brain proposals waiting for review, or `null` while that count is unknown. */
  waitingBrainPages: number | null;
  onReviewBrainPages?: () => void;
  onSelectCandidate: (id: string) => void;
  onSelectClaim: (id: string) => void;
  onSelectIdentityReview: (id: string) => void;
}) {
  const queryClient = useQueryClient();
  const [kind, setKind] = useState<ReviewKind>(
    selectedIdentityReviewId ? 'identities' : 'proposals'
  );
  const [cursors, setCursors] = useState<Record<ReviewKind, string[]>>({
    proposals: [],
    conflicts: [],
    identities: [],
    access: [],
  });
  const [refreshes, setRefreshes] = useState<Record<ReviewKind, number>>({
    proposals: 0,
    conflicts: 0,
    identities: 0,
    access: 0,
  });
  const [reflectionOnly, setReflectionOnly] = useState(false);
  const [reason, setReason] = useState('');
  const [successMessage, setSuccessMessage] = useState('');
  const [accessSearch, setAccessSearch] = useState('');
  const [selectedAccessMemberId, setSelectedAccessMemberId] = useState<string>();
  const [selectedAccessGrantKey, setSelectedAccessGrantKey] = useState('');
  const accessDecisionKeys = useRef<Record<string, string>>({});
  useEffect(() => {
    if (selectedIdentityReviewId) setKind('identities');
  }, [selectedIdentityReviewId]);
  const cursor = cursors[kind].at(-1);
  const candidatesQuery = useQuery({
    queryKey: ['knowledge-review-candidates', cursor, refreshes.proposals, reflectionOnly],
    queryFn: () => fetchKnowledgeCandidates({ pageSize: 100, cursor, reflectionOnly }),
    enabled: kind === 'proposals',
  });
  const selectedCandidate =
    candidatesQuery.data?.candidates.find(item => item.id === selectedCandidateId) ??
    candidatesQuery.data?.candidates[0];
  const candidateDetailQuery = useQuery({
    queryKey: ['knowledge-review-candidate', selectedCandidate?.id],
    queryFn: () => fetchKnowledgeCandidate(selectedCandidate!.id),
    enabled: kind === 'proposals' && Boolean(selectedCandidate),
  });
  const candidate = candidateDetailQuery.data?.candidate ?? selectedCandidate;
  const conflictsQuery = useQuery({
    queryKey: ['knowledge-review-conflicts', cursor, refreshes.conflicts],
    queryFn: () => fetchKnowledgeConflicts({ pageSize: 100, cursor }),
    enabled: kind === 'conflicts',
  });
  const [selectedConflictId, setSelectedConflictId] = useState<string>();
  const selectedConflict =
    conflictsQuery.data?.conflicts.find(item => item.id === selectedConflictId) ??
    conflictsQuery.data?.conflicts[0];
  const identitiesQuery = useQuery({
    queryKey: ['knowledge-review-identities', cursor, refreshes.identities],
    queryFn: () => fetchKnowledgeIdentityReviews({ pageSize: 100, cursor }),
    enabled: kind === 'identities' && canManage,
    retry: false,
  });
  const [selectedIdentityId, setSelectedIdentityId] = useState<string>();
  const selectedIdentity =
    identitiesQuery.data?.reviews.find(
      item => item.id === (selectedIdentityReviewId ?? selectedIdentityId)
    ) ?? identitiesQuery.data?.reviews[0];
  const identityReviewId = selectedIdentityReviewId ?? selectedIdentity?.id;
  const identityDetailQuery = useQuery({
    queryKey: ['knowledge-review-identity', identityReviewId],
    queryFn: () => fetchKnowledgeIdentityReview(identityReviewId!),
    enabled: kind === 'identities' && canManage && Boolean(identityReviewId),
  });
  const identity = identityDetailQuery.data?.review ?? selectedIdentity;
  const accessQuery = useQuery({
    queryKey: [
      'knowledge-access-grants',
      accessSearch,
      selectedAccessMemberId,
      cursor,
      refreshes.access,
    ],
    queryFn: () =>
      fetchKnowledgeAccessGrants({
        search: accessSearch,
        memberId: selectedAccessMemberId,
        pageSize: 50,
        cursor,
      }),
    enabled: kind === 'access' && canManage,
    retry: false,
  });
  const selectedAccessMember = accessQuery.data?.selected_member;
  const selectedAccessGrant = accessQuery.data?.grant_catalog.find(
    grant => grant.grant_key === selectedAccessGrantKey
  );
  const selectedAccessAssignment = selectedAccessMember?.assignments.find(
    assignment => assignment.grant_key === selectedAccessGrantKey
  );
  useEffect(() => {
    const catalog = accessQuery.data?.grant_catalog ?? [];
    if (!catalog.some(grant => grant.grant_key === selectedAccessGrantKey)) {
      setSelectedAccessGrantKey(catalog[0]?.grant_key ?? '');
    }
  }, [accessQuery.data?.grant_catalog, selectedAccessGrantKey]);
  const claimAuditQuery = useQuery({
    queryKey: ['knowledge-claim-audit', selectedClaimId],
    queryFn: () => fetchKnowledgeClaimAudit(selectedClaimId!),
    enabled: Boolean(selectedClaimId && canManage),
    retry: false,
  });
  const auditedClaim = selectedClaim ?? claimAuditQuery.data?.revision;
  const refreshAccess = ({ clearMember = false }: { clearMember?: boolean } = {}) => {
    accessDecisionKeys.current = {};
    setCursors(current => ({ ...current, access: [] }));
    setRefreshes(current => ({ ...current, access: current.access + 1 }));
    if (clearMember) {
      setSelectedAccessMemberId(undefined);
      setSelectedAccessGrantKey('');
    }
    queryClient.removeQueries({ queryKey: ['knowledge-access-grants'] });
  };
  const resetReviewPages = (reviewKinds: ReviewKind[], options: { clearClaim?: boolean } = {}) => {
    setCursors(current => {
      const next = { ...current };
      reviewKinds.forEach(reviewKind => {
        next[reviewKind] = [];
      });
      return next;
    });
    setRefreshes(current => {
      const next = { ...current };
      reviewKinds.forEach(reviewKind => {
        next[reviewKind] += 1;
      });
      return next;
    });
    if (reviewKinds.includes('proposals')) {
      onSelectCandidate('');
      queryClient.removeQueries({ queryKey: ['knowledge-review-candidates'] });
      queryClient.removeQueries({ queryKey: ['knowledge-review-candidate'] });
    }
    if (reviewKinds.includes('conflicts')) {
      setSelectedConflictId(undefined);
      queryClient.removeQueries({ queryKey: ['knowledge-review-conflicts'] });
    }
    if (reviewKinds.includes('identities')) {
      setSelectedIdentityId(undefined);
      queryClient.removeQueries({ queryKey: ['knowledge-review-identities'] });
      queryClient.removeQueries({ queryKey: ['knowledge-review-identity'] });
    }
    if (reviewKinds.includes('access')) refreshAccess({ clearMember: true });
    if (options.clearClaim) {
      onSelectClaim('');
      queryClient.removeQueries({ queryKey: ['knowledge-claim-detail'] });
      queryClient.removeQueries({ queryKey: ['knowledge-claim-audit'] });
    }
  };
  const candidateMutation = useMutation({
    mutationFn: ({ decision }: { decision: 'accept' | 'reject' }) =>
      decideKnowledgeCandidate(candidate?.id ?? '', decision, reason),
    onSuccess: (_data, variables) => {
      setReason('');
      resetReviewPages(['proposals']);
      setSuccessMessage(
        variables.decision === 'accept'
          ? 'Accepted as organizational knowledge. The proposal list has reloaded.'
          : 'Proposal rejected. The proposal list has reloaded.'
      );
      void queryClient.invalidateQueries({ queryKey: ['knowledge-workspace'] });
    },
  });
  const claimMutation = useMutation({
    mutationFn: (decision: 'correct' | 'retract') =>
      decision === 'correct'
        ? decideKnowledgeClaim(candidate?.current_claim?.claim_id ?? '', {
            decision,
            replacement_candidate_id: candidate?.id ?? '',
            expected_current_revision_id: candidate?.current_claim?.claim_id ?? '',
            reason,
          })
        : decideKnowledgeClaim(auditedClaim?.claim_id ?? '', {
            decision,
            expected_current_revision_id: auditedClaim?.claim_id ?? '',
            reason,
          }),
    onSuccess: (data, decision) => {
      setReason('');
      queryClient.removeQueries({ queryKey: ['knowledge-claim-detail'] });
      queryClient.removeQueries({ queryKey: ['knowledge-claim-audit'] });
      if (decision === 'correct') {
        resetReviewPages(['proposals', 'conflicts']);
        onSelectClaim(data.accepted_revision_id);
        setSuccessMessage(
          'Current knowledge was corrected. The new version and its audit are open.'
        );
      } else {
        resetReviewPages(['conflicts']);
        setSuccessMessage('Accepted claim withdrawn. Its audit history remains open.');
      }
      void queryClient.invalidateQueries({ queryKey: ['knowledge-workspace'] });
    },
  });
  const identityMutation = useMutation({
    mutationFn: (action: NonNullable<KnowledgeIdentityReview['allowed_actions'][number]>) =>
      decideKnowledgeIdentityReview(identity?.id ?? '', {
        decision: action.decision,
        selected_identity_ids: action.selected_identity_ids,
        selected_evidence_ids:
          identity?.evidence.map(item => item.evidence_id ?? item.id ?? '').filter(Boolean) ?? [],
        expected_revision_ids: action.expected_revision_ids,
        reason,
        reversal_of_identity_revision_id: action.reversal_of_identity_revision_id,
      }),
    onSuccess: (data, action) => {
      setReason('');
      resetReviewPages(['identities']);
      onSelectIdentityReview(data.review_id);
      setSuccessMessage(
        action.decision === 'merge'
          ? 'Identities merged. The decision audit is open.'
          : 'Identity merge reversed. The decision audit is open.'
      );
    },
  });
  const accessMutation = useMutation({
    mutationFn: ({
      decision,
      memberId,
      grantKey,
      expectedVersion,
      idempotencyKey,
    }: {
      decision: 'grant' | 'revoke';
      memberId: string;
      grantKey: string;
      expectedVersion: number;
      idempotencyKey: string;
    }) =>
      decideKnowledgeAccessGrant({
        decision,
        member_id: memberId,
        grant_key: grantKey,
        expected_version: expectedVersion,
        reason: reason.trim(),
        idempotency_key: idempotencyKey,
      }),
    onSuccess: data => {
      setReason('');
      setSuccessMessage(
        data.assignment.status === 'active'
          ? `${data.assignment.grant_label} granted. The current access state has reloaded.`
          : `${data.assignment.grant_label} revoked. The current access state has reloaded.`
      );
      refreshAccess();
      void queryClient.invalidateQueries({ queryKey: ['knowledge-workspace'] });
    },
  });
  const mutationError = [candidateMutation.error, claimMutation.error, identityMutation.error].find(
    Boolean
  );
  const actionError = mutationError ? reviewError(mutationError) : undefined;
  const pagination =
    kind === 'proposals'
      ? candidatesQuery.data?.pagination
      : kind === 'conflicts'
        ? conflictsQuery.data?.pagination
        : kind === 'identities'
          ? identitiesQuery.data?.pagination
          : accessQuery.data?.pagination;
  const loading =
    kind === 'proposals'
      ? candidatesQuery.isPending
      : kind === 'conflicts'
        ? conflictsQuery.isPending
        : kind === 'identities'
          ? identitiesQuery.isPending
          : accessQuery.isPending;
  const error =
    kind === 'proposals'
      ? candidatesQuery.error
      : kind === 'conflicts'
        ? conflictsQuery.error
        : kind === 'identities'
          ? identitiesQuery.error
          : accessQuery.error;
  const advance = () =>
    pagination?.next_cursor &&
    setCursors(current => ({
      ...current,
      [kind]: [...current[kind], pagination.next_cursor],
    }));
  const previous = () =>
    setCursors(current => ({ ...current, [kind]: current[kind].slice(0, -1) }));
  const pending =
    candidateMutation.isPending ||
    claimMutation.isPending ||
    identityMutation.isPending ||
    accessMutation.isPending;
  const canWithdraw =
    canManage &&
    Boolean(claimAuditQuery.data?.active) &&
    claimAuditQuery.data?.allowed_actions?.includes('retract');
  const canAcceptCandidate = canManage && Boolean(candidate?.allowed_actions.includes('accept'));
  const canCorrectCandidate =
    canManage &&
    Boolean(candidate?.current_claim) &&
    Boolean(candidate?.allowed_actions.includes('correct'));
  const canRejectCandidate = canManage && Boolean(candidate?.allowed_actions.includes('reject'));
  const canRevokeAccess = selectedAccessAssignment?.status === 'active';
  const canGrantAccess = Boolean(selectedAccessGrant?.assignable) && !canRevokeAccess;
  const accessDecision: 'grant' | 'revoke' = canRevokeAccess ? 'revoke' : 'grant';
  const canDecideAccess = canRevokeAccess || canGrantAccess;
  const accessDecisionBlocked = accessDecisionRequiresReload(accessMutation.error);
  const nextIdentityReviewId = identityMutation.data?.next_review_href
    ?.split('/')
    .filter(Boolean)
    .at(-1);

  return {
    canManage,
    waitingBrainPages,
    onReviewBrainPages,
    onSelectCandidate,
    onSelectClaim,
    onSelectIdentityReview,
    kind,
    setKind,
    cursors,
    setCursors,
    reflectionOnly,
    setReflectionOnly,
    reason,
    setReason,
    successMessage,
    setSuccessMessage,
    accessSearch,
    setAccessSearch,
    setSelectedAccessMemberId,
    selectedAccessGrantKey,
    setSelectedAccessGrantKey,
    accessDecisionKeys,
    candidatesQuery,
    candidate,
    conflictsQuery,
    setSelectedConflictId,
    selectedConflict,
    identitiesQuery,
    identity,
    accessQuery,
    selectedAccessMember,
    selectedAccessGrant,
    selectedAccessAssignment,
    claimAuditQuery,
    auditedClaim,
    refreshAccess,
    resetReviewPages,
    candidateMutation,
    claimMutation,
    identityMutation,
    accessMutation,
    actionError,
    pagination,
    loading,
    error,
    advance,
    previous,
    pending,
    canWithdraw,
    canAcceptCandidate,
    canCorrectCandidate,
    canRejectCandidate,
    accessDecision,
    canDecideAccess,
    accessDecisionBlocked,
    nextIdentityReviewId,
  };
}
export type ReviewViewModel = ReturnType<typeof useKnowledgeReview>;

export function ReviewPanel(props: Parameters<typeof useKnowledgeReview>[0]) {
  const model = useKnowledgeReview(props);
  const zone = useDisplayTimeZone();
  const {
    canManage,
    onSelectCandidate,
    onSelectClaim,
    kind,
    setKind,
    cursors,
    setCursors,
    reflectionOnly,
    setReflectionOnly,
    reason,
    setReason,
    successMessage,
    setSuccessMessage,
    candidatesQuery,
    conflictsQuery,
    setSelectedConflictId,
    selectedConflict,
    identitiesQuery,
    claimAuditQuery,
    auditedClaim,
    refreshAccess,
    resetReviewPages,
    claimMutation,
    accessMutation,
    loading,
    error,
    advance,
    previous,
    pending,
    canWithdraw,
  } = model;
  return (
    <div className="knowledge-review-workbench">
      <div className="knowledge-card-heading">
        <div>
          <p className="knowledge-overline">Review</p>
          <h2>Keep organizational knowledge correct</h2>
        </div>
        <Select
          aria-label="Review work"
          width={240}
          value={kind}
          options={[
            { label: 'Proposed claims', value: 'proposals' },
            { label: 'Conflicts', value: 'conflicts' },
            ...(canManage
              ? [
                  { label: 'Identity', value: 'identities' },
                  { label: 'Access', value: 'access' },
                ]
              : []),
          ]}
          onChange={value => {
            setKind(value as ReviewKind);
            setReason('');
            setSuccessMessage('');
            if (value !== 'access') accessMutation.reset();
          }}
        />
      </div>
      {kind === 'proposals' ? (
        <Select
          aria-label="Proposal source"
          width={240}
          value={reflectionOnly ? 'reflection' : 'all'}
          options={[
            { label: 'All proposals', value: 'all' },
            { label: 'Reflection', value: 'reflection' },
          ]}
          onChange={value => {
            setReflectionOnly(value === 'reflection');
            setCursors(previous => ({ ...previous, proposals: [] }));
            onSelectCandidate('');
          }}
        />
      ) : null}
      {successMessage ? (
        <Banner
          tone="success"
          title="Decision recorded"
          message={successMessage}
          dismissible={false}
        />
      ) : null}
      {error ? (
        <PageError
          message={
            kind === 'access' && error instanceof ApiClientError && error.status === 404
              ? 'This member is no longer active in your organization. Choose another member.'
              : kind === 'access' && error instanceof ApiClientError && error.status === 409
                ? 'Access changed. Reload the current member before deciding.'
                : error instanceof ApiClientError && error.status === 409
                  ? 'Knowledge changed. Reload the review.'
                  : errorMessage(error)
          }
          onRetry={() => {
            if (kind === 'access') {
              refreshAccess({
                clearMember: error instanceof ApiClientError && error.status === 404,
              });
              return;
            }
            if (error instanceof ApiClientError && error.status === 409) {
              resetReviewPages([kind], { clearClaim: kind === 'conflicts' });
              return;
            }
            if (kind === 'proposals') void candidatesQuery.refetch();
            else if (kind === 'conflicts') void conflictsQuery.refetch();
            else void identitiesQuery.refetch();
          }}
        />
      ) : null}
      {loading ? <KnowledgeLoading /> : null}
      <ReviewSection1 {...model} />
      {kind === 'conflicts' && conflictsQuery.data ? (
        <div className="knowledge-review-layout">
          <section className="knowledge-review-list" aria-label="Unresolved conflicts">
            <ResearchTable
              ariaLabel="Unresolved knowledge conflicts"
              rows={conflictsQuery.data.conflicts}
              columns={[
                {
                  field: 'subject_ref',
                  headerName: 'About',
                  flex: 1.5,
                  minWidth: 180,
                  valueGetter: params => subjectLabel(params.data?.subject_ref ?? ''),
                },
                {
                  field: 'claim_type',
                  headerName: 'Topic',
                  width: 130,
                  valueGetter: params => humanize(params.data?.claim_type ?? ''),
                },
                {
                  headerName: 'Competing claims',
                  width: 130,
                  valueGetter: params => `${params.data?.claims.length ?? 0} current claims`,
                },
              ]}
              getRowId={item => item.id}
              height={480}
              onRowClick={item => {
                setSelectedConflictId(item.id);
                const claimId = item.claims[0]?.claim_id;
                if (claimId) onSelectClaim(claimId);
              }}
              emptyTitle="No unresolved conflicts"
              emptyBody="Current authorized knowledge does not need a conflict decision."
            />
            <KnowledgePageControls
              pagination={conflictsQuery.data.pagination}
              noun="conflicts"
              hasPrevious={cursors.conflicts.length > 0}
              onPrevious={previous}
              onNext={advance}
            />
          </section>
          <section className="knowledge-review-detail">
            {selectedConflict ? (
              <article className="knowledge-candidate-detail">
                <div className="knowledge-detail-header">
                  <div>
                    <p className="knowledge-overline">Conflicting accepted knowledge</p>
                    <h2>{subjectLabel(selectedConflict.subject_ref)}</h2>
                  </div>
                  <Pill label={`${selectedConflict.claims.length} current claims`} tone="warning" />
                </div>
                <div className="knowledge-conflict-claims" aria-label="Competing statements">
                  {selectedConflict.claims.map(claim => (
                    <article key={claim.claim_id}>
                      <strong>{claim.text}</strong>
                      <span>Version {claim.revision_number}</span>
                      {canManage ? (
                        <Button
                          label="Review this claim"
                          variant="ghost"
                          size="sm"
                          icon="none"
                          onClick={() => onSelectClaim(claim.claim_id)}
                        />
                      ) : null}
                    </article>
                  ))}
                </div>
                <EvidenceList evidence={selectedConflict.evidence} />
                <div className="knowledge-actions knowledge-review-actions">
                  {selectedConflict.allowed_actions.includes('correct') ? (
                    <Button
                      label="Review correction proposals"
                      variant="secondary"
                      icon="arrow"
                      onClick={() => {
                        setKind('proposals');
                        setReason('');
                      }}
                    />
                  ) : null}
                </div>
              </article>
            ) : (
              <EmptyState
                glyph="alert"
                title="Choose a conflict"
                body="Compare its current evidence before correcting or withdrawing a claim."
              />
            )}
          </section>
        </div>
      ) : null}
      <ReviewSection2 {...model} />
      {auditedClaim && canManage ? (
        <aside className="knowledge-review-audit">
          <p className="knowledge-overline">Claim audit</p>
          <strong>
            {claimAuditQuery.isPending
              ? 'Loading claim audit'
              : claimAuditQuery.data?.active
                ? 'Current version on record'
                : claimAuditQuery.data?.withdrawal
                  ? 'Withdrawal history'
                  : 'Claim audit'}
          </strong>
          <p>{auditedClaim.text}</p>
          {claimAuditQuery.data?.withdrawal ? (
            <p>
              {claimAuditQuery.data.withdrawal.reason} ·{' '}
              {shortDate(claimAuditQuery.data.withdrawal.created_at, zone)}
            </p>
          ) : claimAuditQuery.data?.active ? (
            <p>This is the current version on record.</p>
          ) : claimMutation.isSuccess && claimMutation.data.status === 'retracted' ? (
            <p role="status">The withdrawal was recorded. Its audit history is available here.</p>
          ) : (
            <p>Waiting for the server-audited claim status.</p>
          )}
          {claimAuditQuery.isError ? (
            <p className="knowledge-muted">The audit history is unavailable right now.</p>
          ) : null}
          {claimAuditQuery.data?.history.length ? (
            <section className="knowledge-audit-history" aria-label="Version history">
              <p className="knowledge-overline">Version history</p>
              {claimAuditQuery.data.history.map(revision => (
                <article key={revision.revision_id}>
                  <strong>Version {revision.revision_number}</strong>
                  <p>{revision.text}</p>
                  <small>Recorded {shortDate(revision.created_at, zone)}</small>
                  <EvidenceList evidence={revision.evidence ?? []} />
                </article>
              ))}
            </section>
          ) : null}
          {canWithdraw ? (
            <div className="knowledge-actions knowledge-review-actions">
              <label>
                <span>Reason for withdrawal (required)</span>
                <Textarea
                  value={reason}
                  placeholder="Explain why this accepted claim must be withdrawn."
                  onChange={event => setReason(event.currentTarget.value)}
                />
              </label>
              <Button
                label="Withdraw accepted claim"
                variant="danger"
                icon="none"
                status={pending ? 'loading' : 'idle'}
                disabled={pending || !reason.trim()}
                onClick={() => claimMutation.mutate('retract')}
              />
            </div>
          ) : null}
        </aside>
      ) : null}
    </div>
  );
}
