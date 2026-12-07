import { routeAvailable, routeById } from '@/app/routes';
import { ApiClientError } from '@/data/apiClient';
import { minimalEntitlements } from '@/data/entitlementsDefaults';
import {
  fetchKnowledgeClaim,
  fetchKnowledgeProfiles,
  fetchKnowledgeWorkspace,
  recoverKnowledgeSource,
  type KnowledgeSource,
  type KnowledgeWorkspacePayload,
  type KnowledgeWorkspaceSection,
} from '@/data/organizationKnowledge';
import { useEntitlements } from '@/data/useEntitlements';
import { Button, Tabs } from '@/design-system';
import { useMutation, useQuery } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { BrainPanel, isAdminRole } from './brain/BrainPanel';
import { canSubmitBrainKnowledge, useWaitingBrainPages } from './brain/useWaitingBrainPages';
import './KnowledgeWorkspace.css';
import { WikiPanel } from './wiki/WikiPanel';

import {
  KnowledgeContextComparison,
  KnowledgeLoading,
  PageError,
  errorMessage,
} from './KnowledgeContextComparison';
import { ProfilesPanel } from './KnowledgeProfiles';
import { ReviewPanel } from './KnowledgeReview';
import { SourcesPanel, type RecoveryFeedback } from './KnowledgeSources';
import { readerHref, safeReaderReturn } from './wiki/companyBrainReaderState';
type WorkspaceTab = 'reader' | 'profiles' | 'sources' | 'review' | 'brain' | 'explore';
const managementOptions = [
  { label: 'Profiles', value: 'profiles' },
  { label: 'Review', value: 'review' },
  { label: 'Sources', value: 'sources' },
  { label: 'Context comparison', value: 'explore' },
];
const RECOVERY_POLLING_STATUSES = new Set(['queued', 'running', 'retrying']);

export function sourceRecoveryRefetchInterval(
  tab: string,
  workspace: Pick<KnowledgeWorkspacePayload, 'sources'> | undefined
): number | false {
  if (tab !== 'sources') return false;
  return workspace?.sources?.some(source =>
    RECOVERY_POLLING_STATUSES.has(source.operational_health?.latest_attempt?.status ?? '')
  )
    ? 3_000
    : false;
}

/**
 * Tabs whose body reads the workspace payload.
 *
 * ``review`` and ``brain`` read only ``can_manage`` out of that payload, so they
 * must not be held behind it: measured on staging 2026-11-06, the workspace
 * browse answered in over 60s while the Brain review queue answered in about 5s,
 * and Review and Brain sat on the loading skeleton for the whole wait. Their
 * ``canManage`` now comes from the entitlements role, which is the same authority
 * the payload's ``can_manage`` is computed from (backend ``IsOrganizationAdmin``
 * over ``resolve_actor_platform_role``, sent as entitlements ``role``).
 *
 * ``profiles`` needs the payload itself (selection and profile list), ``sources``
 * needs ``sources``, and ``explore`` needs ``claims``/``relationships``/paging.
 */

/**
 * The read intent a tab asks the server for.
 *
 * One intent per payload-reading tab, so the server computes only what the tab
 * renders and omits the rest. ``review`` and ``brain`` read their own endpoints and
 * make no workspace request at all. Measured on staging 2026-11-07: the full body is
 * ~25 s and 333 KB; ``profiles`` is 3 s and 8.7 KB.
 */
export function workspaceSectionForTab(tab: WorkspaceTab): KnowledgeWorkspaceSection | null {
  if (tab === 'profiles') return 'profiles';
  if (tab === 'sources') return 'sources';
  if (tab === 'explore') return 'explore';
  return null;
}

/** Whether a tab reads the workspace payload at all: one mapping, not two. */
export function workspaceTabNeedsRead(tab: WorkspaceTab): boolean {
  return workspaceSectionForTab(tab) !== null;
}

export function KnowledgePage() {
  const navigate = useNavigate();
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const rawRequestedTab = searchParams.get('view');
  const requestedTab =
    rawRequestedTab && rawRequestedTab.toLowerCase().startsWith('brain')
      ? 'brain'
      : rawRequestedTab;
  const selectedProfile = searchParams.get('profile') ?? '';
  const selectedClaimId = searchParams.get('claim') ?? undefined;
  const selectedIdentityReviewId = searchParams.get('identity_review') ?? undefined;
  const management =
    requestedTab === 'profiles' ||
    requestedTab === 'sources' ||
    requestedTab === 'review' ||
    requestedTab === 'brain' ||
    (requestedTab === 'explore' && Boolean(searchParams.get('state') || selectedProfile));
  const tab: WorkspaceTab = selectedIdentityReviewId
    ? 'review'
    : management
      ? (requestedTab as WorkspaceTab)
      : 'reader';
  const selectedCandidateId = searchParams.get('candidate') ?? undefined;
  const search = searchParams.get('search') ?? '';
  const workspaceState = searchParams.get('state') ?? '';
  const [searchDraft, setSearchDraft] = useState(search);
  const pageScope = `${search}\u0000${selectedProfile}`;
  const [pageState, setPageState] = useState({
    scope: pageScope,
    map: [] as string[],
    explore: [] as string[],
  });
  const entitlementsQuery = useEntitlements();
  const entitlements = entitlementsQuery.data ?? minimalEntitlements;
  // Strictly not weaker than the payload's can_manage: the server compares the
  // normalized role against TENANT_ADMIN_ROLES, this compares the same role
  // verbatim, so an out-of-vocabulary casing denies here and grants there. Read
  // from the live payload rather than the merged fallback, which carries no role.
  const canManage = isAdminRole(entitlementsQuery.data?.role);
  // The Brain queue's waiting count: one shared read over the same cache entry
  // BrainPanel uses, admin-only, and `null` (never 0) until it is known.
  const waitingBrainPages = useWaitingBrainPages({ canManage });
  const waitingBrainTotal = waitingBrainPages.total;
  const tabOptions = managementOptions.map(option =>
    option.value === 'review' && waitingBrainTotal
      ? { ...option, count: waitingBrainTotal }
      : option
  );
  const brainReviewLabel = waitingBrainTotal
    ? `Review Brain proposals – ${waitingBrainTotal} waiting`
    : 'Review Brain proposals';
  const workspaceReadRequired = workspaceTabNeedsRead(tab);
  const recoveryKeys = useRef<Record<string, { key: string; attemptId?: string }>>({});
  const pageableTab = tab === 'explore' ? tab : null;
  const pageCursors = pageState.scope === pageScope && pageableTab ? pageState[pageableTab] : [];
  const pageCursor = pageCursors.at(-1);
  const pageSize = 100;

  useEffect(() => setSearchDraft(search), [search]);
  useEffect(() => {
    if (pageState.scope !== pageScope) {
      setPageState({ scope: pageScope, map: [], explore: [] });
    }
  }, [pageScope, pageState.scope]);

  const profilesQuery = useQuery({
    queryKey: ['knowledge-profiles'],
    queryFn: fetchKnowledgeProfiles,
    enabled: tab === 'profiles' || tab === 'explore',
  });
  const workspaceSections = workspaceSectionForTab(tab);
  const workspaceQuery = useQuery({
    // The intent is part of the key: a tab switch must not read another tab's
    // payload, where a section this tab renders would simply be absent.
    queryKey: [
      'knowledge-workspace',
      workspaceSections,
      search,
      selectedProfile,
      pageSize,
      pageCursor,
    ],
    queryFn: () =>
      fetchKnowledgeWorkspace({
        // ``enabled`` guarantees a non-null intent before this runs.
        sections: workspaceSections as KnowledgeWorkspaceSection,
        search,
        profile: selectedProfile,
        pageSize,
        cursor: pageCursor,
      }),
    enabled: workspaceReadRequired && workspaceSections !== null,
    retry: (count, error) =>
      !(error instanceof ApiClientError && error.status === 403) && count < 2,
    refetchInterval: query => sourceRecoveryRefetchInterval(tab, query.state.data),
  });
  const [recoveryFeedback, setRecoveryFeedback] = useState<RecoveryFeedback>();
  const recoveryMutation = useMutation({
    mutationFn: ({ sourceKey, idempotencyKey }: { sourceKey: string; idempotencyKey: string }) =>
      recoverKnowledgeSource(sourceKey, idempotencyKey),
    onSuccess: (result, variables) => {
      recoveryKeys.current[variables.sourceKey] = {
        key: variables.idempotencyKey,
        attemptId: result.attempt.attempt_id,
      };
      if (!RECOVERY_POLLING_STATUSES.has(result.attempt.status)) {
        delete recoveryKeys.current[variables.sourceKey];
      }
      setRecoveryFeedback({
        kind: 'attempt',
        sourceKey: variables.sourceKey,
        sourceLabel: result.provider.label,
        status: result.attempt.status,
      });
      void workspaceQuery.refetch();
    },
    onError: (error, variables) => {
      setRecoveryFeedback({
        kind: 'error',
        sourceKey: variables.sourceKey,
        message: `${errorMessage(error)} Try recovery again when the provider is available.`,
      });
    },
  });
  const selectedClaimQuery = useQuery({
    queryKey: ['knowledge-claim-detail', selectedClaimId],
    queryFn: () => fetchKnowledgeClaim(selectedClaimId!),
    enabled: tab === 'review' && Boolean(selectedClaimId),
    retry: false,
  });

  function advancePage(nextCursor: string) {
    if (!pageableTab || !nextCursor) return;
    setPageState(current => {
      const scoped =
        current.scope === pageScope ? current : { scope: pageScope, map: [], explore: [] };
      return { ...scoped, [pageableTab]: [...scoped[pageableTab], nextCursor] };
    });
  }

  function previousPage() {
    if (!pageableTab) return;
    setPageState(current => {
      if (current.scope !== pageScope) return current;
      return { ...current, [pageableTab]: current[pageableTab].slice(0, -1) };
    });
  }

  function restartPage() {
    if (!pageableTab) return;
    setPageState(current => ({ ...current, scope: pageScope, [pageableTab]: [] }));
  }

  function updateParams(values: Record<string, string | null>) {
    const next = new URLSearchParams(searchParams);
    for (const [key, value] of Object.entries(values)) {
      if (value) next.set(key, value);
      else next.delete(key);
    }
    setSearchParams(next, { replace: false });
  }

  function ownerActionPath(source: KnowledgeSource): string | null {
    const action = source.owner_action;
    if (!action) return null;
    const route = routeById[action.route_id];
    if (!route || !routeAvailable(entitlements, route)) return null;
    try {
      const target = new URL(action.href, window.location.origin);
      return target.origin === window.location.origin && target.pathname === route.path
        ? `${target.pathname}${target.search}`
        : null;
    } catch {
      return null;
    }
  }

  function recoverSource(source: KnowledgeSource) {
    setRecoveryFeedback(undefined);
    const previous = recoveryKeys.current[source.key];
    const latest = source.operational_health?.latest_attempt;
    // A confirmed terminal attempt permits new work; an uncertain response keeps its key.
    if (
      latest &&
      latest.attempt_id === previous?.attemptId &&
      !RECOVERY_POLLING_STATUSES.has(latest.status)
    ) {
      delete recoveryKeys.current[source.key];
    }
    const attempt = (recoveryKeys.current[source.key] ??= { key: globalThis.crypto.randomUUID() });
    recoveryMutation.mutate({ sourceKey: source.key, idempotencyKey: attempt.key });
  }

  function openManagement(view: string) {
    updateParams({ view, reader_return: `${location.pathname}${location.search}` });
  }
  function returnToReader() {
    navigate(readerHref(safeReaderReturn(searchParams.get('reader_return'))));
  }
  return (
    <section
      className="knowledge-page"
      data-testid="knowledge-workspace"
      aria-label="Company Brain"
    >
      <header className="knowledge-page-header">
        {tab === 'reader' ? (
          <div>
            <h1 className="rb-type-title">Company Brain</h1>
          </div>
        ) : (
          <div className="knowledge-management-title">
            <h1 className="rb-type-page">Company Brain</h1>
          </div>
        )}
        {tab === 'reader' ? (
          <div className="knowledge-page-actions">
            {canSubmitBrainKnowledge(entitlementsQuery.data?.role) ? (
              <Button label="Add knowledge" variant="primary" onClick={() => openManagement('brain')} />
            ) : null}
            <Button label="Manage" variant="secondary" icon="none" onClick={() => openManagement('profiles')} />
          </div>
        ) : (
          <Button
            label="Return to reader"
            variant="secondary"
            icon="none"
            onClick={returnToReader}
          />
        )}
      </header>
      <WikiPanel active={tab === 'reader'} />
      {tab !== 'reader' ? (
        <>
          <nav className="knowledge-section-nav" aria-label="Manage knowledge">
            <Tabs
              options={tabOptions}
              value={tab === 'brain' ? 'review' : tab}
              onValueChange={value =>
                updateParams({
                  view: value,
                  state: value === 'explore' ? 'compare' : null,
                })
              }
            />
          </nav>
          {workspaceReadRequired && workspaceQuery.isPending ? <KnowledgeLoading /> : null}
          {workspaceReadRequired && workspaceQuery.isError ? (
            <PageError
              message={
                workspaceQuery.error instanceof ApiClientError &&
                workspaceQuery.error.status === 409
                  ? 'Knowledge changed. Reload this page.'
                  : errorMessage(workspaceQuery.error)
              }
              onRetry={() => {
                if (pageCursors.length) restartPage();
                else void workspaceQuery.refetch();
              }}
            />
          ) : null}
          {tab === 'review' || tab === 'brain' ? (
            <div className="knowledge-work-area">
              {tab === 'review' ? (
                <>
                  <div className="knowledge-review-entry">
                    <Button
                      label={brainReviewLabel}
                      variant="secondary"
                      icon="none"
                      onClick={() => updateParams({ view: 'brain' })}
                    />
                  </div>
                  <ReviewPanel
                    selectedCandidateId={selectedCandidateId}
                    selectedClaim={selectedClaimQuery.data?.claim}
                    selectedClaimId={selectedClaimId}
                    selectedIdentityReviewId={selectedIdentityReviewId}
                    canManage={canManage}
                    waitingBrainPages={waitingBrainTotal}
                    onReviewBrainPages={() => updateParams({ view: 'brain' })}
                    onSelectCandidate={candidate => updateParams({ candidate })}
                    onSelectClaim={claim =>
                      updateParams({ claim, candidate: null, identity_review: null })
                    }
                    onSelectIdentityReview={review =>
                      updateParams({
                        identity_review: review || null,
                        candidate: null,
                        claim: null,
                      })
                    }
                  />
                </>
              ) : null}
              {tab === 'brain' ? <BrainPanel canManage={canManage} /> : null}
            </div>
          ) : null}
          {workspaceReadRequired && workspaceQuery.data && !workspaceQuery.isError ? (
            <div className="knowledge-work-area">
              {tab === 'profiles' ? (
                profilesQuery.isError ? (
                  <PageError
                    message={errorMessage(profilesQuery.error)}
                    onRetry={() => void profilesQuery.refetch()}
                  />
                ) : (
                  <ProfilesPanel
                    profiles={profilesQuery.data ?? []}
                    selectedProfileId={selectedProfile}
                    selection={workspaceQuery.data.selection}
                    canManage={workspaceQuery.data.can_manage}
                    onSelect={profile => updateParams({ profile })}
                    onSaved={profile => updateParams({ profile: profile.id })}
                  />
                )
              ) : null}
              {tab === 'sources' ? (
                <SourcesPanel
                  sources={workspaceQuery.data.sources ?? []}
                  canOpenOwner={source => Boolean(ownerActionPath(source))}
                  onOpenOwner={source => {
                    const target = ownerActionPath(source);
                    if (target) navigate(target);
                  }}
                  onRecover={recoverSource}
                  recoveringSourceKey={
                    recoveryMutation.isPending ? recoveryMutation.variables?.sourceKey : undefined
                  }
                  recoveryFeedback={recoveryFeedback}
                />
              ) : null}
              {tab === 'explore' ? (
                <KnowledgeContextComparison
                  claims={workspaceQuery.data.claims ?? []}
                  relationships={workspaceQuery.data.relationships ?? []}
                  profiles={profilesQuery.data ?? []}
                  selectedProfile={selectedProfile}
                  searchDraft={searchDraft}
                  selection={workspaceQuery.data.selection}
                  workspaceState={workspaceState}
                  onSearchDraft={setSearchDraft}
                  onSearch={() => updateParams({ search: searchDraft || null, claim: null })}
                  onClearSearch={() => {
                    setSearchDraft('');
                    updateParams({ search: null, claim: null });
                  }}
                  onSelectClaim={claim =>
                    navigate(
                      readerHref({
                        kind: 'page',
                        pageKey: claim,
                        revision: null,
                        focusClaim: claim,
                        addressKind: 'claim_revision',
                      })
                    )
                  }
                  onProfile={profile => updateParams({ profile: profile || null, claim: null })}
                  onClearProfile={() => updateParams({ profile: null, search: null, claim: null })}
                  onCompare={() => updateParams({ state: 'compare', profile: null, claim: null })}
                  onShowExcluded={() => updateParams({ state: 'excluded', claim: null })}
                  onCloseState={() => updateParams({ state: null })}
                  pagination={workspaceQuery.data.pagination}
                  hasPreviousPage={pageCursors.length > 0}
                  onPreviousPage={previousPage}
                  onNextPage={() => advancePage(workspaceQuery.data.pagination.next_cursor)}
                />
              ) : null}
            </div>
          ) : null}
        </>
      ) : null}
    </section>
  );
}
export const KnowledgeWorkspace = KnowledgePage;
