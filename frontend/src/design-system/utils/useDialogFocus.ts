import { useEffect, useRef, type RefObject } from 'react';

const focusable =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function useDialogFocus(
  active: boolean,
  containerRef: RefObject<HTMLElement | null>,
  onClose: () => void
) {
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!active) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const items = () =>
      Array.from(containerRef.current?.querySelectorAll<HTMLElement>(focusable) ?? []);
    const focusFirst = () => {
      const container = containerRef.current;
      if (!container) return false;
      (items()[0] ?? container)?.focus();
      return true;
    };
    let cancelled = false;
    let focusFrame: number | null = null;
    const focusWhenMounted = () => {
      if (cancelled || focusFirst()) return;
      focusFrame = window.requestAnimationFrame(() => {
        focusFrame = null;
        focusWhenMounted();
      });
    };
    if (!focusFirst()) {
      queueMicrotask(focusWhenMounted);
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key !== 'Tab') return;
      const nodes = items();
      if (!nodes.length) {
        event.preventDefault();
        return;
      }
      const first = nodes[0];
      const last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => {
      cancelled = true;
      if (focusFrame !== null) window.cancelAnimationFrame(focusFrame);
      document.removeEventListener('keydown', onKeyDown);
      previous?.focus();
    };
  }, [active, containerRef]);
}
