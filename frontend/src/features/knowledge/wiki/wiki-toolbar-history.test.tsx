/**
 * Sweep P1-9 (VISUAL-SWEEP-2026-10-27.md): on the graph tab the canvas toolbar showed a
 * breadcrumb that repeated the active tab's name ("Graph view" under the "Graph view" tab) and a
 * Back arrow with nowhere to go. The toolbar now appears only when the canvas has history in
 * either direction, and it no longer repeats the tab name.
 */
import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { WikiToolbar } from './WikiTabStrip';

function renderToolbar(canBack: boolean, canForward: boolean) {
  const onBack = vi.fn();
  const onForward = vi.fn();
  const view = render(
    <WikiToolbar canBack={canBack} canForward={canForward} onBack={onBack} onForward={onForward} />
  );
  return { ...view, onBack, onForward };
}

describe('Company Brain canvas toolbar (sweep P1-9)', () => {
  it('is not rendered when there is no history, so no dead Back arrow sits on the graph tab', () => {
    const { container } = renderToolbar(false, false);
    expect(screen.queryByRole('toolbar', { name: 'Page navigation' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull();
    expect(container).toBeEmptyDOMElement();
  });

  it('offers Back when the canvas can go back, and repeats no tab name beside it', () => {
    const { onBack } = renderToolbar(true, false);
    expect(screen.getByRole('toolbar', { name: 'Page navigation' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Back' })).toBeEnabled();
    // The toolbar carries only its two arrows: no breadcrumb text that repeats the tab.
    expect(screen.getByRole('toolbar', { name: 'Page navigation' }).textContent).toBe('');
    screen.getByRole('button', { name: 'Back' }).click();
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('keeps Forward available when only forward history exists', () => {
    renderToolbar(false, true);
    expect(screen.getByRole('button', { name: 'Forward' })).toBeEnabled();
    expect(screen.queryByRole('button', { name: 'Back' })).toBeNull();
  });
});
