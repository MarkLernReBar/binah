/**
 * Sweep P0-4 (VISUAL-SWEEP-2026-10-27.md): the floating Ask Binah launcher covers content it
 * should not. On the Knowledge graph it sits over the canvas's zoom controls at the bottom-right.
 *
 * The zoom group lifts above the launcher while the launcher floats, with the same clearance the
 * rail reserves. The contract is pinned on the stylesheet because the layout is a fixed corner
 * offset, not something jsdom can measure.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

const css = readFileSync(path.join(__dirname, 'Wiki.css'), 'utf8');

/** The declarations of the rule whose selector is exactly `selector` (whitespace-insensitive). */
function ruleFor(selector: string): string {
  const normalized = css.replace(/\s+/g, ' ');
  const wanted = selector.replace(/\s+/g, ' ').trim();
  const start = normalized.indexOf(`${wanted} {`);
  if (start < 0) throw new Error(`no rule ${wanted} in Wiki.css`);
  const open = normalized.indexOf('{', start);
  return normalized.slice(open + 1, normalized.indexOf('}', open));
}

describe('Knowledge graph zoom group clears the Ask Binah launcher (sweep P0-4)', () => {
  it('lifts the zoom group above the desktop launcher while it floats', () => {
    const body = ruleFor(
      "body:has(.rb-aria-launcher:not([data-placement='header'], [data-visibility='hidden'])) .wiki-graph-zoom"
    );
    expect(body).toMatch(/inset-block-end:\s*calc\(var\(--rb-space-3xl\)\s*\*\s*2\)/);
  });

  it('lifts it further for the compact launcher, which is the later and winning rule', () => {
    const compact = ruleFor(
      "body:has( .rb-aria-launcher[data-compact='true']:not( [data-placement='header'], [data-visibility='hidden'] ) ) .wiki-graph-zoom"
    );
    expect(compact).toMatch(
      /inset-block-end:\s*calc\(var\(--rb-space-3xl\) \+ var\(--rb-space-xl\) \+ var\(--rb-space-xs\)\)/
    );
    // The compact rule must come after the desktop rule so it wins when both selectors match.
    expect(css.indexOf("data-compact='true']:not(")).toBeGreaterThan(
      css.indexOf(
        "body:has(.rb-aria-launcher:not([data-placement='header'], [data-visibility='hidden']))"
      )
    );
  });

  it('keeps the preview-cap sentence clear of the launcher, whose width it must not run under', () => {
    // The cap ("...The library is larger than this first view...") sits in the band the floating
    // pill covers. Its line box stops short of the launcher's width, plus its 20px inset: 128px + 20px,
    // rounded up to four 40px steps. The compact circle needs two steps.
    const desktop = ruleFor(
      "body:has(.rb-aria-launcher:not([data-placement='header'], [data-visibility='hidden'])) .company-brain-graph-cap"
    );
    expect(desktop).toMatch(/padding-inline-end:\s*calc\(var\(--rb-space-3xl\)\s*\*\s*4\)/);
    const compact = ruleFor(
      "body:has( .rb-aria-launcher[data-compact='true']:not( [data-placement='header'], [data-visibility='hidden'] ) ) .company-brain-graph-cap"
    );
    expect(compact).toMatch(/padding-inline-end:\s*calc\(var\(--rb-space-3xl\)\s*\*\s*2\)/);
  });
});
