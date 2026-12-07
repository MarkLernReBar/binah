import { ApiClientError } from '@/data/apiClient';

/**
 * True when a catalog read failed because the reader may no longer read the library:
 * a 401 (no credential) or a 403 (authenticated, not permitted).
 *
 * The library surfaces stop and clear what they hold instead of showing a page or a
 * count the reader is no longer allowed to see. A 404 is a different class — the page
 * or the read moved — and the caller decides it, because a graph continuation treats
 * it as a stale chain while a first page read treats it as an expired address.
 */
export function isAuthorityLoss(error: unknown): boolean {
  return error instanceof ApiClientError && (error.status === 401 || error.status === 403);
}
