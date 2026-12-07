import { useEffect, useState } from 'react';

export type PresentationState = 'entering' | 'visible' | 'exiting';

export function usePresence(open: boolean, exitDurationMs = 160) {
  const [present, setPresent] = useState(open);
  const [presentationState, setPresentationState] = useState<PresentationState>(
    open ? 'entering' : 'exiting'
  );

  useEffect(() => {
    let frame: number | null = null;
    let exitTimer: number | null = null;

    if (open) {
      setPresent(true);
      setPresentationState('entering');
      frame = window.requestAnimationFrame(() => setPresentationState('visible'));
    } else if (present) {
      setPresentationState('exiting');
      const reduceMotion =
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (reduceMotion) {
        setPresent(false);
      } else {
        exitTimer = window.setTimeout(() => setPresent(false), exitDurationMs);
      }
    }

    return () => {
      if (frame !== null) window.cancelAnimationFrame(frame);
      if (exitTimer !== null) window.clearTimeout(exitTimer);
    };
  }, [exitDurationMs, open, present]);

  return { present, presentationState };
}
