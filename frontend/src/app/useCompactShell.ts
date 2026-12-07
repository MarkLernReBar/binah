import { useEffect, useState } from 'react';

/**
 * Separation between the compact enter and exit thresholds.
 *
 * A collapse decision whose own layout feeds the width it measures — a
 * scrollbar that appears with the collapsed chrome, a swap that changes the
 * measured box — has no fixed point on a single threshold: the width crosses
 * it, the layout flips, and the flip moves the width back across it. The band
 * makes the decision sticky, so flipping it back takes more than the band
 * rather than a single pixel.
 */
export const COMPACT_HYSTERESIS_PX = 24;

export type CompactBand = { enter: number; exit: number };

/** Enter the compact layout below `enter`; leave it at or above `exit`. */
export function compactBand(breakpoint: number, hysteresis = COMPACT_HYSTERESIS_PX): CompactBand {
  const enter = Math.max(1, Math.round(breakpoint));
  return { enter, exit: enter + Math.max(0, Math.round(hysteresis)) };
}

/**
 * Sticky compact decision. Inside the band between the two queries the
 * previous decision holds, so a measured width that crosses a single threshold
 * cannot oscillate the layout it came from.
 */
export function resolveCompactState(
  previous: boolean,
  matchesEnter: boolean,
  matchesExit: boolean
): boolean {
  if (matchesEnter) {
    return true;
  }
  if (matchesExit) {
    return false;
  }
  return previous;
}

function initialCompact({ enter }: CompactBand): boolean {
  if (typeof window === 'undefined') {
    return false;
  }
  if (typeof window.matchMedia !== 'function') {
    return window.innerWidth < enter;
  }
  return window.matchMedia(`(max-width: ${enter - 1}px)`).matches;
}

/** True when viewport width is below the Command Center compact shell breakpoint. */
export function useCompactShell(breakpoint = 760, hysteresis = COMPACT_HYSTERESIS_PX): boolean {
  const band = compactBand(breakpoint, hysteresis);
  const { enter, exit } = band;
  const [compact, setCompact] = useState(() => initialCompact(band));

  useEffect(() => {
    if (typeof window.matchMedia !== 'function') {
      const sync = () =>
        setCompact(previous =>
          resolveCompactState(previous, window.innerWidth < enter, window.innerWidth >= exit)
        );
      sync();
      window.addEventListener('resize', sync);
      return () => window.removeEventListener('resize', sync);
    }
    const enterQuery = window.matchMedia(`(max-width: ${enter - 1}px)`);
    const exitQuery = window.matchMedia(`(min-width: ${exit}px)`);
    const sync = () =>
      setCompact(previous => resolveCompactState(previous, enterQuery.matches, exitQuery.matches));
    sync();
    enterQuery.addEventListener('change', sync);
    exitQuery.addEventListener('change', sync);
    return () => {
      enterQuery.removeEventListener('change', sync);
      exitQuery.removeEventListener('change', sync);
    };
  }, [enter, exit]);

  return compact;
}
