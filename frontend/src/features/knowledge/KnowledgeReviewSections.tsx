import {
  Banner,
  Button,
  Card,
  EmptyState,
  Input,
  Pill,
  ResearchTable,
  Select,
  Textarea,
} from '@/design-system';
import { useDisplayTimeZone } from '@/lib/time/useDisplayTimeZone';
import { EvidenceList } from './KnowledgeEvidenceList';
import { humanize, shortDate } from './knowledgeFormat';

import { KnowledgePageControls } from './KnowledgeContextComparison';
import { accessGrantError, type ReviewViewModel } from './KnowledgeReview';
type CandidateProposalKind = 'wiki_correction' | 'correction' | 'new_knowledge';

type CandidateProposalCopyFields = {
  claim_type: string;
  text: string;
  current_claim?: { text: string } | null;
};

const CANDIDATE_PROPOSAL_LABELS: Record<CandidateProposalKind, string> = {
  wiki_correction: 'Correction to a wiki page claim',
  correction: 'Correction to current knowledge',
  new_knowledge: 'Proposed new knowledge',
};

function candidateProposalKind(candidate: CandidateProposalCopyFields): CandidateProposalKind {
  if (candidate.claim_type === 'wiki_correction') return 'wiki_correction';
  return candidate.current_claim ? 'correction' : 'new_knowledge';
}

function candidateProposalLabel(candidate: CandidateProposalCopyFields): string {
  return CANDIDATE_PROPOSAL_LABELS[candidateProposalKind(candidate)];
}

function candidateProposalHeadline(candidate: CandidateProposalCopyFields): string {
  const kind = candidateProposalKind(candidate);
  if (kind === 'wiki_correction') return CANDIDATE_PROPOSAL_LABELS.wiki_correction;
  return candidate.text.trim() ? candidate.text : CANDIDATE_PROPOSAL_LABELS[kind];
}

export function ReviewSection1(model: ReviewViewModel) {
  const {
    onSelectCandidate,
    kind,
    cursors,
    reflectionOnly,
    reason,
    setReason,
    setSuccessMessage,
    candidatesQuery,
    candidate,
    candidateMutation,
    claimMutation,
    actionError,
    advance,
    previous,
    pending,
    canAcceptCandidate,
    canCorrectCandidate,
    canRejectCandidate,
    canManage,
    waitingBrainPages,
    onReviewBrainPages,
  } = model;
  const zone = useDisplayTimeZone();
  const waitingBrainCount = waitingBrainPages ?? 0;
  const claimsOnPage = candidatesQuery.data?.candidates.length ?? 0;
  const claimsInView = candidatesQuery.data?.pagination.count ?? 0;
  // An empty claims queue is not the whole Review area: while Brain proposals wait
  // it renders a card that names them (the table would show nothing but its own
  // empty state there) and its pager would read "0 proposals in this view".
  const waitingInsteadOfEmptyClaims =
    !reflectionOnly && claimsOnPage === 0 && claimsInView === 0 && waitingBrainCount > 0;
  // "Complete" is a claim about the whole area, so it needs the Brain count read
  // and at zero. An admin whose count is pending or failed, and any non-admin,
  // gets a statement the claims read does support.
  const claimsQueueComplete = !canManage || waitingBrainPages === 0;
  const emptyClaimsTitle = reflectionOnly
    ? 'No reflection proposals'
    : claimsInView > 0
      ? 'No proposals on this page'
      : claimsQueueComplete
        ? 'Review queue complete'
        : 'No proposed claims';
  return (
    <>
      {kind === 'proposals' && candidatesQuery.data ? (
        <div className="knowledge-review-layout">
          <section className="knowledge-review-list" aria-label="Proposed claims">
            {waitingInsteadOfEmptyClaims ? (
              <Card>
                <EmptyState
                  glyph="inbox"
                  title="No proposed claims"
                  body={`${waitingBrainCount} Brain ${
                    waitingBrainCount === 1 ? 'proposal is' : 'proposals are'
                  } waiting in the Company Brain review queue.`}
                >
                  <Button
                    label="Open the Brain queue"
                    icon="none"
                    disabled={!onReviewBrainPages}
                    onClick={onReviewBrainPages}
                  />
                </EmptyState>
              </Card>
            ) : (
              <ResearchTable
                ariaLabel="Proposed knowledge"
                rows={candidatesQuery.data.candidates}
                columns={[
                  {
                    headerName: 'Proposed claim',
                    flex: 1,
                    minWidth: 200,
                    valueGetter: params =>
                      params.data ? candidateProposalHeadline(params.data) : '',
                  },
                  {
                    headerName: 'Risk',
                    width: 80,
                    valueGetter: params => humanize(params.data?.risk ?? 'unknown'),
                  },
                  {
                    headerName: 'Evidence',
                    width: 112,
                    valueGetter: params => {
                      const count = params.data?.evidence.length ?? 0;
                      return `${count} ${count === 1 ? 'cited source' : 'cited sources'}`;
                    },
                  },
                ]}
                getRowId={item => item.id}
                height={480}
                onRowClick={item => {
                  setSuccessMessage('');
                  onSelectCandidate(item.id);
                }}
                emptyTitle={emptyClaimsTitle}
                emptyBody={
                  reflectionOnly
                    ? 'Nothing in the Reflection view is waiting for a decision. Switch to All proposals to see the full queue.'
                    : claimsInView > 0
                      ? `${claimsInView.toLocaleString()} proposed ${
                          claimsInView === 1 ? 'claim is' : 'claims are'
                        } still waiting in this view. Open another page to review them.`
                      : 'There are no proposed claims waiting for a decision.'
                }
              />
            )}
            {waitingInsteadOfEmptyClaims ? null : (
              <KnowledgePageControls
                pagination={candidatesQuery.data.pagination}
                noun="proposals"
                hasPrevious={cursors.proposals.length > 0}
                onPrevious={previous}
                onNext={advance}
              />
            )}
          </section>
          <section className="knowledge-review-detail">
            {candidate ? (
              <article className="knowledge-candidate-detail">
                <div className="knowledge-detail-header">
                  <div>
                    <p className="knowledge-overline">Proposed organizational knowledge</p>
                    <h2>{candidateProposalHeadline(candidate)}</h2>
                  </div>
                  <Pill
                    label={candidateProposalLabel(candidate)}
                    tone={
                      candidateProposalKind(candidate) === 'new_knowledge' ? 'accent' : 'warning'
                    }
                  />
                </div>
                {candidate.reflection ? (
                  <div>
                    <p>
                      {humanize(candidate.reflection.kind)} · Supporting claims:{' '}
                      {candidate.reflection.supporting_input_count} · Opposing claims:{' '}
                      {candidate.reflection.opposing_input_count}
                    </p>
                    <p>Evidence window ends {shortDate(candidate.reflection.as_of, zone)}.</p>
                    <h3>Supporting evidence</h3>
                    <EvidenceList evidence={candidate.reflection.supporting_evidence} />
                    {candidate.reflection.opposing_evidence.length > 0 ? (
                      <>
                        <h3>Opposing evidence</h3>
                        <EvidenceList evidence={candidate.reflection.opposing_evidence} />
                      </>
                    ) : null}
                    {candidate.reflection.unknowns.map(unknown => (
                      <p key={unknown}>{unknown}</p>
                    ))}
                    {candidate.reflection.coverage.truncated ? (
                      <p>This run reached its input limit; coverage is partial.</p>
                    ) : null}
                    <p>Suggested next step: {candidate.reflection.proposed_next_step}</p>
                  </div>
                ) : (
                  <EvidenceList evidence={candidate.evidence} />
                )}
                {candidate.current_claim ? (
                  <Banner
                    tone="info"
                    title="This evidence would correct current knowledge"
                    message={
                      'Current wording: “' +
                      candidate.current_claim.text +
                      '” The correction applies only if version ' +
                      candidate.current_claim.revision_number +
                      ' is still current.'
                    }
                    dismissible={false}
                  />
                ) : null}
                {canCorrectCandidate || canRejectCandidate ? (
                  <label>
                    <span>
                      Reason {candidate.current_claim ? 'for correction' : 'if rejecting'}
                      {candidate.current_claim ? ' (required)' : ' (required for rejection)'}
                    </span>
                    <Textarea
                      value={reason}
                      placeholder={
                        candidate.current_claim
                          ? 'Explain why this evidence corrects the current claim.'
                          : 'Add a reason for rejecting this proposal.'
                      }
                      onChange={event => setReason(event.currentTarget.value)}
                    />
                  </label>
                ) : null}
                {actionError ? (
                  <Banner
                    tone={actionError.handoff ? 'warn' : 'danger'}
                    title={
                      actionError.handoff
                        ? 'This decision needs its owner'
                        : 'Decision was not recorded'
                    }
                    message={actionError.message}
                    dismissible={false}
                  >
                    {actionError.handoff ? (
                      <Button
                        label={actionError.handoff.action_label}
                        icon="arrow"
                        onClick={() => window.location.assign(actionError.handoff!.href)}
                      />
                    ) : null}
                  </Banner>
                ) : null}
                <div className="knowledge-actions knowledge-review-actions">
                  {canAcceptCandidate ? (
                    <Button
                      label="Accept as organizational knowledge"
                      icon="check"
                      status={pending ? 'loading' : 'idle'}
                      disabled={pending}
                      onClick={() => candidateMutation.mutate({ decision: 'accept' })}
                    />
                  ) : null}
                  {canCorrectCandidate ? (
                    <Button
                      label="Correct current knowledge"
                      icon="check"
                      status={pending ? 'loading' : 'idle'}
                      disabled={pending || !reason.trim()}
                      onClick={() => claimMutation.mutate('correct')}
                    />
                  ) : null}
                  {canRejectCandidate ? (
                    <Button
                      label="Reject proposed claim"
                      variant="danger"
                      icon="none"
                      status={pending ? 'loading' : 'idle'}
                      disabled={pending || !reason.trim()}
                      onClick={() => candidateMutation.mutate({ decision: 'reject' })}
                    />
                  ) : null}
                </div>
              </article>
            ) : (
              <EmptyState
                glyph="check"
                title="Choose a proposal"
                body="Open a proposed claim to inspect its authorized evidence."
              />
            )}
          </section>
        </div>
      ) : null}
    </>
  );
}
export function ReviewSection2(model: ReviewViewModel) {
  const {
    canManage,
    onSelectIdentityReview,
    kind,
    cursors,
    setCursors,
    reason,
    setReason,
    setSuccessMessage,
    accessSearch,
    setAccessSearch,
    setSelectedAccessMemberId,
    selectedAccessGrantKey,
    setSelectedAccessGrantKey,
    accessDecisionKeys,
    identitiesQuery,
    identity,
    accessQuery,
    selectedAccessMember,
    selectedAccessGrant,
    selectedAccessAssignment,
    refreshAccess,
    identityMutation,
    accessMutation,
    actionError,
    advance,
    previous,
    pending,
    accessDecision,
    canDecideAccess,
    accessDecisionBlocked,
    nextIdentityReviewId,
  } = model;
  const zone = useDisplayTimeZone();
  return (
    <>
      {kind === 'access' && canManage && accessQuery.data ? (
        <div className="knowledge-review-layout">
          <section className="knowledge-review-list" aria-label="Organization members">
            <div className="knowledge-access-search">
              <label>
                <span>Find a member</span>
                <Input
                  value={accessSearch}
                  placeholder="Search by name or email"
                  onChange={event => {
                    accessMutation.reset();
                    setAccessSearch(event.currentTarget.value);
                    setSelectedAccessMemberId(undefined);
                    setSelectedAccessGrantKey('');
                    setCursors(current => ({ ...current, access: [] }));
                  }}
                />
              </label>
            </div>
            <ResearchTable
              ariaLabel="Organization members"
              rows={accessQuery.data.members}
              columns={[
                { field: 'display_name', headerName: 'Member', flex: 1, minWidth: 180 },
                { field: 'email', headerName: 'Email', minWidth: 180 },
                { field: 'role_label', headerName: 'Role', width: 110 },
              ]}
              getRowId={member => member.member_id}
              height={420}
              onRowClick={member => {
                accessMutation.reset();
                setSuccessMessage('');
                setReason('');
                setSelectedAccessMemberId(member.member_id);
                setSelectedAccessGrantKey('');
                setCursors(current => ({ ...current, access: [] }));
              }}
              emptyTitle="No active members match"
              emptyBody="Try another name or email. Only active members in this organization appear here."
            />
            <nav className="knowledge-access-pages" aria-label="Member pages">
              <Button
                label="Previous members"
                variant="secondary"
                size="sm"
                icon="none"
                disabled={!cursors.access.length}
                onClick={previous}
              />
              <Button
                label="More members"
                variant="secondary"
                size="sm"
                icon="none"
                disabled={!accessQuery.data.pagination.next_cursor}
                onClick={advance}
              />
            </nav>
          </section>
          <section className="knowledge-review-detail">
            {selectedAccessMember ? (
              <article className="knowledge-candidate-detail">
                <div className="knowledge-detail-header">
                  <div>
                    <p className="knowledge-overline">Knowledge access</p>
                    <h2>{selectedAccessMember.display_name}</h2>
                    <p>
                      {selectedAccessMember.role_label}
                      {selectedAccessMember.email ? ` · ${selectedAccessMember.email}` : ''}
                    </p>
                  </div>
                </div>
                {selectedAccessGrant ? (
                  <>
                    <Select
                      aria-label="Knowledge grant"
                      value={selectedAccessGrantKey}
                      options={accessQuery.data.grant_catalog.map(grant => ({
                        label: grant.label,
                        value: grant.grant_key,
                      }))}
                      onChange={value => {
                        accessMutation.reset();
                        setSelectedAccessGrantKey(value);
                        setReason('');
                      }}
                    />
                    <div className="knowledge-access-state">
                      <Pill
                        label={
                          selectedAccessAssignment?.status === 'active'
                            ? 'Access granted'
                            : selectedAccessAssignment?.status === 'revoked'
                              ? 'Access revoked'
                              : 'No active access'
                        }
                        tone={selectedAccessAssignment?.status === 'active' ? 'accent' : 'neutral'}
                      />
                      <p>
                        {selectedAccessGrant.policy_refs.length
                          ? `Used by ${selectedAccessGrant.policy_refs.map(policy => policy.label).join(', ')}.`
                          : 'This retired access grant remains available only to review or revoke an existing assignment.'}
                      </p>
                      {selectedAccessAssignment ? (
                        <p>
                          {humanize(selectedAccessAssignment.last_decision.decision)} recorded{' '}
                          {shortDate(selectedAccessAssignment.last_decision.decided_at, zone)} ·{' '}
                          {selectedAccessAssignment.last_decision.reason}
                        </p>
                      ) : (
                        <p>This member does not have this knowledge access.</p>
                      )}
                    </div>
                    {canDecideAccess ? (
                      <label>
                        <span>
                          Reason for {accessDecision === 'grant' ? 'granting' : 'revoking'} access
                          (required)
                        </span>
                        <Textarea
                          value={reason}
                          placeholder={
                            accessDecision === 'grant'
                              ? 'Explain why this member needs this knowledge access.'
                              : 'Explain why this knowledge access must be revoked.'
                          }
                          onChange={event => setReason(event.currentTarget.value)}
                        />
                      </label>
                    ) : (
                      <p className="knowledge-muted">
                        This retired access grant cannot be granted again.
                      </p>
                    )}
                    {accessMutation.error ? (
                      <Banner
                        tone="danger"
                        title="Access decision was not recorded"
                        message={accessGrantError(accessMutation.error)}
                        dismissible={false}
                      >
                        <Button
                          label="Reload access"
                          variant="secondary"
                          size="sm"
                          icon="refresh"
                          onClick={() => {
                            accessMutation.reset();
                            refreshAccess();
                          }}
                        />
                      </Banner>
                    ) : null}
                    {canDecideAccess ? (
                      <div className="knowledge-actions knowledge-review-actions">
                        <Button
                          label={`${accessDecision === 'grant' ? 'Grant' : 'Revoke'} ${selectedAccessGrant.label}`}
                          variant={accessDecision === 'grant' ? 'primary' : 'danger'}
                          icon={accessDecision === 'grant' ? 'check' : 'none'}
                          status={accessMutation.isPending ? 'loading' : 'idle'}
                          disabled={
                            accessMutation.isPending || accessDecisionBlocked || !reason.trim()
                          }
                          onClick={() => {
                            const expectedVersion = selectedAccessAssignment?.version ?? 0;
                            const decisionKey = [
                              accessDecision,
                              selectedAccessMember.member_id,
                              selectedAccessGrant.grant_key,
                              expectedVersion,
                              reason.trim(),
                            ].join(':');
                            const idempotencyKey = (accessDecisionKeys.current[decisionKey] ??=
                              globalThis.crypto.randomUUID());
                            accessMutation.mutate({
                              decision: accessDecision,
                              memberId: selectedAccessMember.member_id,
                              grantKey: selectedAccessGrant.grant_key,
                              expectedVersion,
                              idempotencyKey,
                            });
                          }}
                        />
                      </div>
                    ) : null}
                  </>
                ) : (
                  <EmptyState
                    glyph="shield"
                    title="No knowledge grants are available"
                    body="This organization has no active restricted-knowledge policies to assign."
                  />
                )}
              </article>
            ) : (
              <EmptyState
                glyph="users"
                title="Choose an organization member"
                body="Select an active member to review their current knowledge access."
              />
            )}
          </section>
        </div>
      ) : null}
      {kind === 'identities' && !canManage ? (
        <EmptyState
          glyph="shield"
          title="Identity review is restricted"
          body="Only organization admins can inspect or resolve identity ambiguity."
        />
      ) : null}
      {kind === 'identities' && canManage && identitiesQuery.data ? (
        <div className="knowledge-review-layout">
          <section className="knowledge-review-list" aria-label="Identity reviews">
            <ResearchTable
              ariaLabel="Identity reviews"
              rows={identitiesQuery.data.reviews}
              columns={[
                { field: 'status', headerName: 'Status', minWidth: 110 },
                {
                  headerName: 'Identities',
                  valueGetter: params => {
                    const count = params.data?.identities.length ?? 0;
                    return `${count} ${count === 1 ? 'identity' : 'identities'}`;
                  },
                },
                {
                  headerName: 'Evidence',
                  valueGetter: params => {
                    const count = params.data?.evidence.length ?? 0;
                    return `${count} ${count === 1 ? 'cited source' : 'cited sources'}`;
                  },
                },
              ]}
              getRowId={item => item.id}
              height={480}
              onRowClick={item => {
                setSuccessMessage('');
                onSelectIdentityReview(item.id);
              }}
              emptyTitle="No identity ambiguity needs review"
              emptyBody="Resolved identity lineage remains available through its audit receipt."
            />
            <KnowledgePageControls
              pagination={identitiesQuery.data.pagination}
              noun="identity reviews"
              hasPrevious={cursors.identities.length > 0}
              onPrevious={previous}
              onNext={advance}
            />
          </section>
          <section className="knowledge-review-detail">
            {identity ? (
              <article className="knowledge-candidate-detail">
                <p className="knowledge-overline">Identity lineage</p>
                <h2>{identity.identities.map(item => item.canonical_id).join(' and ')}</h2>
                <EvidenceList evidence={identity.evidence} />
                {identity.decision ? (
                  <aside className="knowledge-review-audit" aria-label="Identity decision audit">
                    <p className="knowledge-overline">Decision audit</p>
                    <strong>{humanize(identity.status)}</strong>
                    <p>{identity.decision.reason}</p>
                    <p>Recorded {shortDate(identity.decision.receipt.created_at, zone)}</p>
                    {identity.lineage.length ? (
                      <ul className="knowledge-audit-lineage">
                        {identity.lineage.map((event, index) => (
                          <li key={`${String(event.identity_revision_id ?? 'event')}-${index}`}>
                            {humanize(String(event.event_type ?? 'identity decision'))} ·{' '}
                            {shortDate(String(event.effective_at ?? ''), zone)}
                          </li>
                        ))}
                      </ul>
                    ) : null}
                  </aside>
                ) : (
                  <label>
                    <span>Reason for this identity decision (required)</span>
                    <Textarea
                      value={reason}
                      placeholder="Explain why this identity decision is supported."
                      onChange={event => setReason(event.currentTarget.value)}
                    />
                  </label>
                )}
                {actionError ? (
                  <Banner
                    tone="danger"
                    title="Identity decision was not recorded"
                    message={actionError.message}
                    dismissible={false}
                  />
                ) : null}
                <div className="knowledge-actions knowledge-review-actions">
                  {identity.allowed_actions.map((action, index) => (
                    <Button
                      key={`${action.decision}-${index}`}
                      label={
                        action.decision === 'merge'
                          ? 'Merge verified identities'
                          : 'Reverse this merge'
                      }
                      icon="check"
                      status={pending ? 'loading' : 'idle'}
                      disabled={pending || !reason.trim()}
                      onClick={() => identityMutation.mutate(action)}
                    />
                  ))}
                  {nextIdentityReviewId ? (
                    <Button
                      label="Review the reversible merge"
                      variant="secondary"
                      icon="arrow"
                      onClick={() => onSelectIdentityReview(nextIdentityReviewId)}
                    />
                  ) : null}
                  {identity.decision ? (
                    <Button
                      label="Return to identity reviews"
                      variant="secondary"
                      icon="none"
                      onClick={() => onSelectIdentityReview('')}
                    />
                  ) : null}
                </div>
              </article>
            ) : (
              <EmptyState
                glyph="users"
                title="Choose an identity review"
                body="Only server-authorized identity and evidence records can be used here."
              />
            )}
          </section>
        </div>
      ) : null}
    </>
  );
}
