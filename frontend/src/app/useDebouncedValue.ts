import { useEffect, useState } from 'react';

/**
 * Default quiet period for typed search boxes. Long enough to coalesce a burst
 * of keystrokes into one request, short enough to still feel live.
 */
export const SEARCH_DEBOUNCE_MS = 300;

/**
 * Returns `value` after it has stopped changing for `delayMs`.
 *
 * The first change is debounced as well, so a single keystroke does not issue
 * a request of its own. Pass `isImmediate` to let chosen values (for example an
 * emptied search box) commit without waiting; a pending timer is then
 * superseded rather than left to fire a stale value later.
 */
export function useDebouncedValue<T>(
  value: T,
  delayMs: number = SEARCH_DEBOUNCE_MS,
  isImmediate?: (next: T) => boolean
): T {
  const [debounced, setDebounced] = useState(value);
  const immediate = isImmediate?.(value) ?? false;

  useEffect(() => {
    if (immediate) {
      setDebounced(value);
      return undefined;
    }
    const timer = setTimeout(() => setDebounced(value), delayMs);
    return () => clearTimeout(timer);
  }, [value, delayMs, immediate]);

  // While an immediate value is current, return it in the same render instead
  // of one render later, so no request is issued for the stale term.
  return immediate ? value : debounced;
}
