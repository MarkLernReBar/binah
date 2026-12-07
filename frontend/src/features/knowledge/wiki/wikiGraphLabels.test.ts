/**
 * Sweep P0-1 (VISUAL-SWEEP-2026-10-27.md): graph labels stack into an unreadable pile in the
 * dense centre, because every high-degree node drew its label and nothing culled them.
 *
 * These tests pin the placement contract: labels are placed in priority order, a label whose
 * box would touch one already placed is dropped, and the mandatory label (the hovered or
 * focused page) is always placed.
 */
import { describe, expect, it } from 'vitest';
import { labelsOverlap, placeLabels, type LabelCandidate } from './wikiGraphLabels';

const FONT = 11;

function candidate(
  id: string,
  x: number,
  y: number,
  overrides: Partial<LabelCandidate> = {}
): LabelCandidate {
  return { id, x, y, text: `Page ${id}`, mandatory: false, ...overrides };
}

/** A deterministic scatter (no Math.random) so the placement assertions are reproducible. */
function scatter(count: number, spread: number): LabelCandidate[] {
  let seed = 7;
  const next = () => {
    seed = (seed * 1103515245 + 12345) & 0x7fffffff;
    return seed / 0x7fffffff;
  };
  return Array.from({ length: count }, (_, index) =>
    candidate(`n${index}`, (next() - 0.5) * spread, (next() - 0.5) * spread, {
      text: `Recharging owner services ${index}`,
    })
  );
}

describe('placeLabels (sweep P0-1: label pile)', () => {
  it('drops a label that would sit on one already placed, keeping the earlier-ranked label', () => {
    const shown = placeLabels([candidate('first', 0, 0), candidate('second', 2, 2)], FONT);
    expect([...shown]).toEqual(['first']);
  });

  it('keeps labels that do not touch', () => {
    const shown = placeLabels(
      [candidate('a', 0, 0), candidate('b', 400, 0), candidate('c', 0, 200)],
      FONT
    );
    expect([...shown].sort()).toEqual(['a', 'b', 'c']);
  });

  it('always places the mandatory label, even over an earlier candidate, and lets it block the rest', () => {
    const shown = placeLabels(
      [candidate('other', 0, 0), candidate('active', 1, 1, { mandatory: true })],
      FONT
    );
    expect(shown.has('active')).toBe(true);
    expect(shown.has('other')).toBe(false);
  });

  it('never leaves two placed labels overlapping, however dense the input', () => {
    const candidates = scatter(300, 120);
    const shown = placeLabels(candidates, FONT);
    const placed = candidates.filter(c => shown.has(c.id));
    expect(placed.length).toBeGreaterThan(0);
    expect(placed.length).toBeLessThan(candidates.length);
    for (let i = 0; i < placed.length; i++) {
      for (let j = i + 1; j < placed.length; j++) {
        expect(labelsOverlap(placed[i], placed[j], FONT)).toBe(false);
      }
    }
  });

  it('shows more labels as the view zooms in, since the same labels take less of the canvas', () => {
    const candidates = scatter(200, 300);
    const at1 = placeLabels(candidates, FONT / 1).size;
    const at2 = placeLabels(candidates, FONT / 2).size;
    expect(at2).toBeGreaterThanOrEqual(at1);
  });

  it('is deterministic for the same input order', () => {
    const candidates = scatter(120, 200);
    expect([...placeLabels(candidates, FONT)]).toEqual([...placeLabels(candidates, FONT)]);
  });
});
