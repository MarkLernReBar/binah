import { useEffect, useState } from 'react';

/**
 * Whole seconds a whole-library read has been pending. It restarts at zero each time
 * `pending` turns on, so a long wait reads as elapsed time instead of a line that never
 * changes.
 */
export function useElapsedSeconds(pending: boolean): number {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    if (!pending) return;
    const timer = setInterval(() => setSeconds(elapsed => elapsed + 1), 1_000);
    return () => {
      clearInterval(timer);
      setSeconds(0);
    };
  }, [pending]);
  return seconds;
}

/**
 * A loading line with its elapsed seconds. The seconds sit outside what a live region
 * announces: announcing every tick would read the wait aloud once a second, so the words
 * are announced and the count stays visual.
 */
export function LoadingElapsed({ label, seconds }: { label: string; seconds: number }) {
  return (
    <>
      {label}... <span aria-hidden="true">{seconds} s</span>
    </>
  );
}
