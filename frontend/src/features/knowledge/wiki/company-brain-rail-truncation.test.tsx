/**
 * Sweep P0-2 (VISUAL-SWEEP-2026-10-27.md): rail page names clipped mid-word with no
 * ellipsis ("Personalized Property Manageme", "McCraken Property Managemer").
 *
 * Measured on the served build's fixture: the title is a bare text node inside a
 * `display: flex` row, so the row's `text-overflow: ellipsis` never applies to it.
 * The fix gives the title its own truncating box and keeps the full title reachable
 * through a native tooltip (DESIGN.md §3.2: truncation preserves the full value).
 */
import { render, screen, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { CompanyBrainTree } from './CompanyBrainTree';
import { catalogFixture, readerFixture } from './companyBrainReaderFixtures';

const css = readFileSync(path.join(__dirname, 'Wiki.css'), 'utf8');
const LONG_TITLE = 'Personalized Property Management Group of the Inland Empire, Region Two';

/** The declarations of one plain (non-media) rule, by its exact selector. */
function ruleBody(selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = css.match(new RegExp(`(?:^|\\n)${escaped}\\s*\\{([^}]*)\\}`));
  if (!match) throw new Error(`no rule for ${selector} in Wiki.css`);
  return match[1];
}

describe('Company Brain rail page titles (sweep P0-2)', () => {
  it('gives a long page title its own truncating box with the full title as a tooltip', () => {
    const page = readerFixture({ pageKey: 'article:long-title', title: LONG_TITLE });
    render(
      <CompanyBrainTree
        catalog={catalogFixture([page.entry])}
        query={{}}
        search=""
        onSearch={() => undefined}
        collapsed={[]}
        onCollapsed={() => undefined}
        onContinueFacets={() => undefined}
        busy={false}
        error=""
        onQuery={() => undefined}
        onContinue={() => undefined}
        onOpen={() => undefined}
        onClose={() => undefined}
      />
    );
    const row = screen.getByRole('button', { name: new RegExp(LONG_TITLE) });
    const title = within(row).getByText(LONG_TITLE, { selector: '.company-brain-tree-page-title' });
    expect(title).toHaveAttribute('title', LONG_TITLE);
  });

  it('truncates the title box with an ellipsis and lets it shrink inside the flex row', () => {
    const title = ruleBody('.company-brain-tree-page-title');
    expect(title).toMatch(/text-overflow:\s*ellipsis/);
    expect(title).toMatch(/overflow:\s*hidden/);
    expect(title).toMatch(/white-space:\s*nowrap/);
    expect(title).toMatch(/min-width:\s*0/);
    expect(title).toMatch(/flex:\s*1 1 auto|flex-grow:\s*1/);
  });
});
