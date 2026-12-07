import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
const css = readFileSync(path.join(__dirname, 'KnowledgeWorkspace.css'), 'utf8');
const managementCss = readFileSync(path.join(__dirname, 'KnowledgeManagement.css'), 'utf8');
const readerCss = readFileSync(path.join(__dirname, 'wiki/Wiki.css'), 'utf8');
describe('One Knowledge frame', () => {
  it('retains bounded frame height and independently scrolling reader instead of an outer gap', () => {
    expect(css).toContain('height: calc(100dvh - 68px)');
    expect(css).toContain(
      'margin-block-end: calc(var(--rb-main-gutter-bottom, calc(var(--rb-space-2xl) * 3)) * -1)'
    );
    expect(readerCss).toMatch(/\.company-brain-scroll\s*\{[^}]*overflow-y: auto/);
    expect(readerCss).toContain('min-height: 0');
  });
  it('gives the waiting count its own line above the reader layout', () => {
    // jsdom cannot evaluate the flex column, so the rule is pinned at source: the strip
    // takes its own height and the three-column layout below stays the flex child that
    // absorbs a short viewport.
    expect(readerCss).toMatch(/\.company-brain-waiting\s*\{[^}]*flex:\s*none/);
  });
  it('collapses tree and context by workspace width, including desktop Binah', () => {
    expect(readerCss).toContain('@container company-brain');
    expect(readerCss).toContain('.show-pages .company-brain-tree');
    expect(readerCss).toContain('.show-links .company-brain-context');
    expect(readerCss).not.toContain('100vw');
  });
});

describe('Knowledge Context Profile card at the narrow main width (CBQA-025)', () => {
  // jsdom cannot evaluate a container query, so the wiring is pinned at the
  // source. The desktop rule stays the four-cell grid; the narrow block gives
  // the copy and the action a full row each and drops the two metrics onto the
  // shared middle row, left-aligned. At 375px the four-cell card squeezed the
  // copy column to zero and clipped the Edit-lens action past the card edge.
  it('keeps the four-cell desktop card and recomposes it below the rb-main 720px container', () => {
    expect(managementCss).toMatch(
      /\.knowledge-profile-card\s*\{[^}]*grid-template-columns:\s*minmax\(0, 1fr\) 120px 120px auto/
    );

    const start = managementCss.indexOf('@container rb-main (max-width: 720px)');
    expect(
      start,
      'KnowledgeManagement.css has no narrow profile-card container block'
    ).toBeGreaterThan(-1);
    const narrow = managementCss.slice(
      start,
      managementCss.indexOf('.knowledge-profile-layout.is-editor', start)
    );
    expect(narrow).toMatch(
      /\.knowledge-profile-card\s*\{[^}]*grid-template-columns:\s*repeat\(2, minmax\(0, 1fr\)\)/
    );
    expect(narrow).toMatch(
      /\.knowledge-profile-card-copy,\s*\.knowledge-profile-card > \.rb-button\s*\{[^}]*grid-column:\s*1 \/ -1/
    );
    expect(narrow).toMatch(/\.knowledge-profile-card-metric\s*\{[^}]*align-items:\s*flex-start/);
  });
});
