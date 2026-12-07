import { useCallback, useEffect, useRef, useState } from 'react';
import type { LibrarySearchState } from './LibrarySearchResults';
import { isAuthorityLoss } from './catalogAuthority';
import { fetchWikiLibrarySearch } from './wikiCatalogAdapter';

/**
 * How long the rail's search box settles before the whole-library read runs, so a word
 * issues one read instead of one per keystroke. Enter does not wait: it runs the question
 * immediately and cancels the pending settle timer.
 */
export const SEARCH_SETTLE_MS = 300;

export type LibrarySearchOptions = {
  /** Null while the panel has no settled authority: no read starts and any read is abandoned. */
  scope: string | null;
  /** The text in the search box; leading and trailing space is not part of the question. */
  query: string;
  /** How many best matches to ask for; the server's own default when omitted. */
  limit?: number;
  /** Called when a read says the reader may no longer read the library. */
  onAuthorityLoss?: () => void;
};

/**
 * The whole-library search for the text in the rail's search box.
 *
 * One read per settled question. A new keystroke cancels the pending read and aborts the
 * one in flight, a scope change or unmount aborts it too, and an answer that arrives for
 * a question the reader is no longer asking is dropped. Nothing here retries on its own:
 * `submit` is the reader's explicit ask (Enter), and a failure is reported as a failure.
 *
 * The last validated answer for the same authority stays on screen, dimmed by the
 * component, while the next question is read; an answer read under another authority is
 * never mixed in. The state is always about the question in the box: no answer yet reads
 * as `loading`, and an empty box (or no authority) reads as `null`, the idle state.
 */
export function useLibrarySearch({
  scope,
  query,
  limit,
  onAuthorityLoss,
}: LibrarySearchOptions): [LibrarySearchState | null, () => void] {
  // The authority is part of the state's identity: an answer read under one authority is
  // never rendered under another, whatever the effect timing does.
  const [answer, setAnswer] = useState<(LibrarySearchState & { scope: string }) | null>(null);
  const authority = useRef(onAuthorityLoss);
  authority.current = onAuthorityLoss;
  // The last validated answer and the authority it was read under.
  const kept = useRef<{ scope: string; result: LibrarySearchState['result'] } | null>(null);
  // One explicit ask, consumed by the next effect run instead of the settle timer.
  const [attempt, setAttempt] = useState(0);
  const immediate = useRef(false);
  const q = query.trim();

  const submit = useCallback(() => {
    if (!query.trim()) return;
    immediate.current = true;
    setAttempt(count => count + 1);
  }, [query]);

  useEffect(() => {
    if (!scope || !q) {
      setAnswer(null);
      kept.current = null;
      // A submit that arrived just as the box cleared must not skip the next question's
      // settle window.
      immediate.current = false;
      return;
    }
    const controller = new AbortController();
    const previous = kept.current;
    setAnswer({
      scope,
      q,
      status: 'loading',
      result: previous && previous.scope === scope ? previous.result : null,
    });
    const settle = immediate.current ? 0 : SEARCH_SETTLE_MS;
    immediate.current = false;
    const timer = setTimeout(() => {
      fetchWikiLibrarySearch(q, { signal: controller.signal, limit })
        .then(result => {
          if (controller.signal.aborted) return;
          kept.current = { scope, result };
          setAnswer({ scope, q, status: 'done', result });
        })
        .catch((error: unknown) => {
          if (controller.signal.aborted) return;
          if (isAuthorityLoss(error)) authority.current?.();
          kept.current = null;
          setAnswer({ scope, q, status: 'error', result: null });
        });
    }, settle);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [scope, q, limit, attempt]);

  if (!scope || !q) return [null, submit];
  if (answer?.scope !== scope || answer.q !== q)
    return [{ q, status: 'loading', result: null }, submit];
  return [{ q: answer.q, status: answer.status, result: answer.result }, submit];
}
