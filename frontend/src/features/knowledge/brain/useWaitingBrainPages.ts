/**
 * One read of the Brain review queue, shared by every surface that says how much
 * is waiting.
 *
 * `QueueView` (`BrainPanel.tsx`) already reads this route for its own questions.
 * The reader banner and the Manage counts read the same cache entry through the
 * same key and the same parser, so a mounted pair issues one in-flight request
 * instead of two, and every accept/dismiss in the panel (which invalidates the
 * `BRAIN_QUEUE_KEY` prefix) refreshes the counts without extra wiring.
 *
 * The route can take seconds (measured ~6 s on staging 2026-11-07, until R2
 * lands), so the count never sits on a render path: a surface renders what the
 * cache already holds and re-renders when it settles. A pending, failed or
 * unreadable answer is `null` — never 0 — so a missing count cannot print
 * "Review queue complete".
 */
import { useQuery } from '@tanstack/react-query';
import { useEntitlements } from '@/data/useEntitlements';
import { useSessionIdentity } from '@/data/useSessionIdentity';
import { fetchBrainQueue } from './brainAdapter';
import type { BrainQueueGroup } from './brainContracts';

/** The queue's cache prefix. `QueueView` builds its keys from it and invalidates it. */
export const BRAIN_QUEUE_KEY = ['brain-review-queue'] as const;

/**
 * The tenant roles that may review Brain proposals, exported so the Manage shell
 * and this read derive `canManage` from the same predicate instead of a copy.
 */
export function isAdminRole(role: string | undefined): boolean {
  return role === 'admin' || role === 'superadmin';
}

/** Every authenticated membership except a viewer may submit a proposal. */
export function canSubmitBrainKnowledge(role: string | undefined): boolean {
  return Boolean(role && role.toLowerCase() !== 'viewer');
}

/** The identity fields the queue read is scoped by. */
export type BrainQueueScopeFields = {
  userId: string | null | undefined;
  organizationId: string | null | undefined;
  role: string | undefined;
};

/**
 * The tenant + actor + role segment the queue key carries, or `null` while any
 * part of it is unknown (the read waits rather than sharing another actor's
 * cached queue).
 */
export function brainQueueScopeKey(fields: BrainQueueScopeFields): string | null {
  const { userId, organizationId, role } = fields;
  if (!userId || !organizationId || !role) return null;
  return `${organizationId}:${userId}:${role}`;
}

/** The question the shared count asks: the unfiltered queue, which is the one `QueueView` opens with. */
export type BrainQueueQuestion = { q?: string; group?: BrainQueueGroup | '' };

/**
 * The queue's cache key. Spread, never nested: this must hash exactly like
 * `QueueView`'s `['brain-review-queue', scope, '', '']` so both observers share
 * one entry, and it must keep the prefix every `invalidateQueries` matches.
 */
export function brainQueueQueryKey(
  scopeKey: string | null,
  question: BrainQueueQuestion = {}
): readonly unknown[] {
  return scopeKey
    ? [...BRAIN_QUEUE_KEY, scopeKey, question.q ?? '', question.group ?? '']
    : [...BRAIN_QUEUE_KEY, 'unavailable'];
}

const DEFAULT_QUESTION: BrainQueueQuestion = { q: '', group: '' };

export type WaitingBrainPagesStatus = 'pending' | 'ready' | 'unavailable';

export type WaitingBrainPages = {
  /** The waiting total, or `null` while it is unknown (pending, failed, or not readable by this viewer). */
  total: number | null;
  /** The same fact as a state, so no caller has to infer it from the number. */
  status: WaitingBrainPagesStatus;
};

/**
 * The number of Brain proposals waiting for review, for an admin who may act on
 * them. A non-admin makes no request and gets no count.
 */
export function useWaitingBrainPages({ canManage }: { canManage: boolean }): WaitingBrainPages {
  const identity = useSessionIdentity();
  const entitlements = useEntitlements();
  const userId = identity.isSuccess ? identity.data.userId : null;
  const organizationId = entitlements.isSuccess ? entitlements.data.organization.id : null;
  const role = entitlements.isSuccess ? entitlements.data.role : undefined;
  const scopeKey = brainQueueScopeKey({ userId, organizationId, role });
  const enabled = canManage && isAdminRole(role) && scopeKey !== null;
  const queue = useQuery({
    queryKey: brainQueueQueryKey(scopeKey, DEFAULT_QUESTION),
    queryFn: () => fetchBrainQueue(DEFAULT_QUESTION),
    enabled,
    retry: false,
    staleTime: 60_000,
    // A count is a standing state, not something a focus should re-ask for.
    refetchOnWindowFocus: false,
  });

  if (!enabled) return { total: null, status: 'unavailable' };
  // A retained value from an earlier success is dropped once a refetch fails: the
  // queue may have changed, and a stale 0 must never read as "nothing waiting".
  if (queue.isError) return { total: null, status: 'unavailable' };
  if (queue.data) return { total: queue.data.total, status: 'ready' };
  return { total: null, status: 'pending' };
}
