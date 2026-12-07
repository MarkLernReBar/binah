import { ApiClientError } from '@/data/apiClient';
import { useEffect, useState } from 'react';
import { fetchWikiPageNeighbors } from './wikiCatalogAdapter';
import type { PageNeighbors } from './wikiPageNeighborsContracts';

/**
 * The page-scoped neighbor read, as a surface state.
 *
 * There is no "empty because it failed" state here on purpose. A page that states a
 * count and then shows nothing is the defect this read closes, so a refusal is its own
 * state carrying the library's own words, and the view names it instead of printing a
 * number. `loading` is likewise distinct from `ready` with no rows.
 */
export type PageNeighborsState =
  | { phase: 'idle' }
  | { phase: 'loading' }
  | { phase: 'ready'; data: PageNeighbors }
  | { phase: 'refused'; status: number | null; detail: string; retry: boolean };

/** The refusal's own words: the server detail when it gave one, never a status code alone. */
export function refusalDetail(error: unknown): { status: number | null; detail: string } {
  if (error instanceof ApiClientError) {
    const payload = error.payload;
    const detail =
      payload && typeof payload === 'object' && 'detail' in payload
        ? String((payload as { detail: unknown }).detail)
        : '';
    return { status: error.status, detail: detail || error.message };
  }
  if (error instanceof Error && error.name === 'CatalogProtocolError')
    return { status: null, detail: error.message };
  return { status: null, detail: 'the library gave no answer' };
}

/**
 * One page's connections, read once per page address.
 *
 * A page's own edges are bounded (one page, one cap), so this is a single request with
 * no cursor and no continuation: the payload either holds them all or states how many
 * it withheld.
 */
export function usePageNeighbors(
  pageKey: string | null,
  depth: 1 | 2 = 2
): {
  state: PageNeighborsState;
  retry: () => void;
} {
  const [state, setState] = useState<PageNeighborsState>({ phase: 'idle' });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!pageKey) {
      setState({ phase: 'idle' });
      return;
    }
    const controller = new AbortController();
    let live = true;
    setState({ phase: 'loading' });
    fetchWikiPageNeighbors(pageKey, { signal: controller.signal, depth })
      .then(data => {
        if (live) setState({ phase: 'ready', data });
      })
      .catch(error => {
        if (!live || controller.signal.aborted) return;
        const { status, detail } = refusalDetail(error);
        setState({ phase: 'refused', status, detail, retry: status === null || status >= 500 });
      });
    return () => {
      live = false;
      controller.abort();
    };
  }, [pageKey, depth, attempt]);
  return { state, retry: () => setAttempt(value => value + 1) };
}
