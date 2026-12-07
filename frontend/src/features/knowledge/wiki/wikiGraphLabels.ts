/**
 * Label placement for the Company Brain graph.
 *
 * The canvas drew every label a high-degree page earned, so the dense centre stacked them into
 * one unreadable pile (VISUAL-SWEEP-2026-10-27, P0-1). This module decides which labels to draw:
 * candidates are placed in the order the caller ranks them, and a candidate whose box would touch
 * a label already placed is dropped. A mandatory candidate (the hovered or focused page) is always
 * placed, and it blocks the labels that would collide with it.
 *
 * Boxes are estimated in world units from the label's font size and length. The estimate is
 * deliberately wide (a per-character advance above the average Inter width) so that two placed
 * labels never touch on screen.
 */

export type LabelCandidate = {
  id: string;
  /** Horizontal centre of the label, in world units. */
  x: number;
  /** Top edge of the label, in world units (the text is drawn hanging from this line). */
  y: number;
  /** The text as drawn, after truncation. */
  text: string;
  /** A mandatory label is placed unconditionally, whatever it overlaps. */
  mandatory: boolean;
};

type Box = { left: number; right: number; top: number; bottom: number };

/** Average advance of one character as a share of the font size, wide enough for Inter 500. */
const CHAR_EM = 0.6;
/** Line box of one label as a share of the font size. */
const LINE_EM = 1.25;
/** Clearance kept around every label box, in world units. */
const GAP = 3;

function labelBox(candidate: LabelCandidate, fontSize: number): Box {
  const width = candidate.text.length * fontSize * CHAR_EM;
  const height = fontSize * LINE_EM;
  return {
    left: candidate.x - width / 2 - GAP,
    right: candidate.x + width / 2 + GAP,
    top: candidate.y - GAP,
    bottom: candidate.y + height + GAP,
  };
}

function boxesOverlap(a: Box, b: Box): boolean {
  return a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
}

/** Whether two labels, drawn at this font size, would touch. Exposed for the placement contract. */
export function labelsOverlap(a: LabelCandidate, b: LabelCandidate, fontSize: number): boolean {
  return boxesOverlap(labelBox(a, fontSize), labelBox(b, fontSize));
}

/**
 * The ids of the labels to draw. Mandatory candidates are placed first, whatever their rank, so
 * the hovered or focused label blocks every label that would collide with it. The rest are placed
 * in the caller's rank order, so the most important labels win a contested spot.
 * Work is candidates x placed labels, and only the labels that stay are compared.
 */
export function placeLabels(candidates: readonly LabelCandidate[], fontSize: number): Set<string> {
  const placed: Box[] = [];
  const shown = new Set<string>();
  for (const candidate of candidates) {
    if (!candidate.mandatory) continue;
    placed.push(labelBox(candidate, fontSize));
    shown.add(candidate.id);
  }
  for (const candidate of candidates) {
    if (candidate.mandatory) continue;
    const box = labelBox(candidate, fontSize);
    if (placed.some(other => boxesOverlap(box, other))) continue;
    placed.push(box);
    shown.add(candidate.id);
  }
  return shown;
}
