/**
 * Query and mutation hooks for the trainer surface.
 *
 * The cache keys are one namespace so a decision can invalidate exactly what it
 * changed: a pick modifies the session's counters, may apply weights, and always
 * changes the next pair — so it invalidates the session detail plus the two
 * operator lists, and nothing else. Invalidating everything would refetch the
 * session list (which the decision does not change) on every click.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import {
  applyTrainerSession,
  approveTrainerSession,
  createContextProfile,
  createTrainerSession,
  fetchTrainerAuditTrail,
  fetchTrainerProfiles,
  fetchTrainerRecenterRuns,
  fetchTrainerSessionDetail,
  fetchTrainerSessions,
  importTrainerComparisons,
  pickTrainerComparison,
  prescreenTrainerSession,
  recenterTrainerSession,
  reviewTrainerSession,
} from './api';
import type {
  TrainerComparisonImportRow,
  TrainerCreateProfileRequest,
  TrainerCreateSessionRequest,
  TrainerPickRequest,
} from './contracts';

export const trainerQueryKeys = {
  all: ['trainer'] as const,
  recenterRuns: () => ['trainer', 'recenter-runs'] as const,
  auditTrail: () => ['trainer', 'audit-trail'] as const,
  sessions: () => ['trainer', 'sessions'] as const,
  profiles: () => ['trainer', 'profiles'] as const,
  session: (sessionId: string | null) => ['trainer', 'session', sessionId] as const,
};

export function useTrainerRecenterRuns() {
  return useQuery({
    queryKey: trainerQueryKeys.recenterRuns(),
    queryFn: fetchTrainerRecenterRuns,
    staleTime: 30_000,
    retry: 1,
  });
}

export function useTrainerAuditTrail() {
  return useQuery({
    queryKey: trainerQueryKeys.auditTrail(),
    queryFn: fetchTrainerAuditTrail,
    staleTime: 30_000,
    retry: 1,
  });
}

export function useTrainerSessions() {
  return useQuery({
    queryKey: trainerQueryKeys.sessions(),
    queryFn: fetchTrainerSessions,
    staleTime: 15_000,
    retry: 1,
  });
}

export function useTrainerSessionDetail(sessionId: string | null) {
  return useQuery({
    queryKey: trainerQueryKeys.session(sessionId),
    queryFn: () => fetchTrainerSessionDetail(sessionId as string),
    // No id, no request: a disabled query rather than a request to a null path.
    enabled: Boolean(sessionId),
    staleTime: 0,
    retry: 1,
  });
}

function useInvalidateAfterDecision() {
  const queryClient = useQueryClient();
  return () => {
    void queryClient.invalidateQueries({ queryKey: trainerQueryKeys.recenterRuns() });
    void queryClient.invalidateQueries({ queryKey: trainerQueryKeys.auditTrail() });
    void queryClient.invalidateQueries({ queryKey: ['trainer', 'session'] });
    void queryClient.invalidateQueries({ queryKey: trainerQueryKeys.sessions() });
  };
}

/**
 * Authoring invalidates the same namespace plus nothing else: a new session,
 * an imported pair, a scored pair or an approval all change the session list's
 * counters and the session detail, and none of them change the audit trail.
 */
function useInvalidateAfterAuthoring() {
  const queryClient = useQueryClient();
  return () => {
    void queryClient.invalidateQueries({ queryKey: trainerQueryKeys.sessions() });
    void queryClient.invalidateQueries({ queryKey: ['trainer', 'session'] });
  };
}

export function useTrainerProfiles(enabled: boolean) {
  return useQuery({
    queryKey: trainerQueryKeys.profiles(),
    queryFn: fetchTrainerProfiles,
    // No authoring capability, no request: a member has no profile picker.
    enabled,
    staleTime: 60_000,
    retry: 1,
  });
}

export function useCreateContextProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: TrainerCreateProfileRequest) => createContextProfile(body),
    onSuccess: () => {
      // The picker reads this list; a new profile has to appear in it without a
      // reload, or the administrator cannot finish the flow they just started.
      void queryClient.invalidateQueries({ queryKey: trainerQueryKeys.profiles() });
    },
  });
}

export function useCreateTrainerSession() {
  const invalidate = useInvalidateAfterAuthoring();
  return useMutation({
    mutationFn: (body: TrainerCreateSessionRequest) => createTrainerSession(body),
    onSuccess: invalidate,
  });
}

export function useImportTrainerComparisons(sessionId: string | null) {
  const invalidate = useInvalidateAfterAuthoring();
  return useMutation({
    mutationFn: (rows: TrainerComparisonImportRow[]) =>
      importTrainerComparisons(sessionId as string, { comparisons: rows }),
    onSuccess: invalidate,
  });
}

export function usePrescreenTrainerSession(sessionId: string | null) {
  const invalidate = useInvalidateAfterAuthoring();
  return useMutation({
    mutationFn: () => prescreenTrainerSession(sessionId as string),
    onSuccess: invalidate,
  });
}

export function useApproveTrainerSession(sessionId: string | null) {
  const invalidate = useInvalidateAfterAuthoring();
  return useMutation({
    mutationFn: () => approveTrainerSession(sessionId as string),
    onSuccess: invalidate,
  });
}

export function usePickTrainerComparison(sessionId: string | null) {
  const invalidate = useInvalidateAfterDecision();
  return useMutation({
    mutationFn: ({
      comparisonId,
      body,
    }: {
      comparisonId: string;
      body: TrainerPickRequest;
    }) => pickTrainerComparison(sessionId as string, comparisonId, body),
    onSuccess: invalidate,
  });
}

export function useApplyTrainerSession(sessionId: string | null) {
  const invalidate = useInvalidateAfterDecision();
  return useMutation({
    mutationFn: () => applyTrainerSession(sessionId as string),
    onSuccess: invalidate,
  });
}

export function useRecenterTrainerSession(sessionId: string | null) {
  const invalidate = useInvalidateAfterDecision();
  return useMutation({
    mutationFn: () => recenterTrainerSession(sessionId as string),
    onSuccess: invalidate,
  });
}

export function useReviewTrainerSession(sessionId: string | null) {
  const invalidate = useInvalidateAfterDecision();
  return useMutation({
    mutationFn: ({ decision, note }: { decision: 'accepted' | 'rejected'; note?: string }) =>
      reviewTrainerSession(sessionId as string, decision, note ?? ''),
    onSuccess: invalidate,
  });
}
