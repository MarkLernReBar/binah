import userEvent from '@testing-library/user-event';
import { render, screen, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { CompanyBrainTree, libraryCountLabel } from './CompanyBrainTree';
import { aroundUnloadedStatus } from './WikiGraph';
import { catalogFixture, readerFixture } from './companyBrainReaderFixtures';
import globalCss from '@/styles.css?raw';
const css = readFileSync(path.join(__dirname, 'Wiki.css'), 'utf8');
describe('Company Brain reading experience', () => {
  it('uses actual workspace width, independently scrolling document and collapsible side access', () => {
    expect(css).toContain('container: company-brain / inline-size');
    expect(css).toContain('@container company-brain (max-width: 1100px)');
    expect(css).toContain('@container company-brain (max-width: 768px)');
    expect(css).toMatch(/\.company-brain-scroll\s*\{[^}]*overflow-y: auto/);
    expect(css).not.toContain('prefers-reduced-motion');
    expect(globalCss).toMatch(
      /@media \(prefers-reduced-motion: reduce\)\s*\{[\s\S]*?\*,\s*\*::before,\s*\*::after\s*\{[^}]*scroll-behavior:\s*auto !important;/
    );
    expect(css).not.toContain('transition: all');
  });
  it('FR19 exposes named search, pages and explicit continuation without invented progress', () => {
    render(
      <CompanyBrainTree
        catalog={catalogFixture([], false)}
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
    expect(screen.getByRole('searchbox', { name: 'Search the whole library' })).toBeVisible();
    expect(screen.getByRole('button', { name: 'Load more pages' })).toBeEnabled();
    expect(screen.getByText('Library count not yet measured')).toBeVisible();
    expect(screen.queryByText(/0 authorized|100%|ETA/)).toBeNull();
  });
  it('retains semantic tokens, visible keyboard focus and explicit hover capability', () => {
    expect(css).toContain('var(--rb-surface)');
    expect(css).toContain('var(--rb-border)');
    expect(css).toContain('var(--rb-space-');
    expect(css).toContain('@media (hover: hover) and (pointer: fine)');
    const source = readFileSync(path.join(__dirname, 'CompanyBrainTree.tsx'), 'utf8');
    expect(source).toContain('rb-focus-ring');
  });
});

it('collapses and re-opens a folder from its header while marking the exact selected page', async () => {
  const page = readerFixture();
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
      selectedKey={page.entry.page_key}
      onQuery={() => undefined}
      onContinue={() => undefined}
      onOpen={() => undefined}
      onClose={() => undefined}
    />
  );
  const summary = screen.getByText('Concept', { selector: 'summary' });
  const row = screen.getByRole('button', { name: /Company overview/ });
  expect(row).toHaveAttribute('aria-current', 'page');
  await userEvent.setup().click(summary);
  expect(row).not.toBeVisible();
  await userEvent.setup().click(summary);
  expect(row).toBeVisible();
});
it('keeps the demo reading width, selected fill and coarse-pointer link targets', () => {
  expect(css).toMatch(/\.company-brain-document\s*\{[^}]*max-width: 720px/);
  expect(css).toMatch(
    /\.company-brain-tree-page\[aria-current='page'\]\s*\{[^}]*background: var\(--rb-teal-soft\)/
  );
  expect(css).toContain('@media (pointer: coarse)');
  expect(css).toContain('min-block-size: calc(var(--rb-space-3xl) + var(--rb-space-2xs))');
});
it('renders the pinned reader density: 28px tree rows, 32px tabs and the six closed roles', () => {
  // The tree is a compact document outline, not a stack of two-line cards.
  const treeRow = /\.company-brain-tree-page,\s*\.company-brain-index-row\s*\{([^}]*)\}/.exec(css);
  expect(treeRow).not.toBeNull();
  expect(treeRow?.[1]).toContain('min-height: 28px');
  expect(treeRow?.[1]).toContain('padding: var(--rb-space-2xs) var(--rb-space-sm)');
  expect(treeRow?.[1]).not.toContain('flex-direction: column');

  // Tabs sit at the bottom of a 40px strip with a 32px face and a raised seam.
  expect(css).toMatch(/\.wiki-tabs\s*\{[^}]*height: 40px/);
  expect(css).toMatch(/\.wiki-tab\s*\{[^}]*height: 32px/);
  expect(css).toMatch(/\.wiki-tab\.is-active\s*\{[^}]*height: 33px/);

  // The six pinned reader steps are the closed definition site in styles.css.
  const styles = readFileSync(path.join(__dirname, '../../../styles.css'), 'utf8');
  for (const role of [
    'reader-title',
    'reader-prose',
    'reader-section',
    'reader-row',
    'reader-tab',
    'reader-rail-heading',
  ]) {
    expect(styles).toContain(`.rb-type-${role} {`);
  }

  const tree = readFileSync(path.join(__dirname, 'CompanyBrainTree.tsx'), 'utf8');
  const tabs = readFileSync(path.join(__dirname, 'WikiTabStrip.tsx'), 'utf8');
  expect(tree).toContain('company-brain-tree-page rb-type-reader-row');
  expect(tabs).toContain('wiki-tab-label rb-type-reader-tab');
});

it('[acceptance] composes one header, one search row, in-tree views, a closed filter disclosure and a footer status', async () => {
  const page = readerFixture();
  const folder = readerFixture({ pageKey: 'article:handbook', title: 'Handbook' });
  folder.entry.classification.filing = {
    state: 'classified',
    basis: 'native_folder',
    folder: 'Playbooks',
  };
  const onQuery = vi.fn();
  const onOpen = vi.fn();
  const onSearch = vi.fn();
  const catalog = catalogFixture([page.entry, folder.entry]);
  render(
    <CompanyBrainTree
      catalog={catalog}
      query={{ q: 'hand', classification: 'concept', filing: 'needs_home' }}
      search="hand"
      onSearch={onSearch}
      collapsed={[]}
      onCollapsed={() => undefined}
      onContinueFacets={() => undefined}
      busy={false}
      error=""
      view="recent"
      onQuery={onQuery}
      onContinue={() => undefined}
      onOpen={onOpen}
      onClose={() => undefined}
    />
  );
  const user = userEvent.setup();
  const tree = screen.getByRole('complementary', { name: 'Pages' });
  // One search row: a search landmark holding only the searchbox, never a submit control.
  const search = within(tree).getByRole('search', { name: 'Library search' });
  expect(within(search).getByRole('searchbox', { name: 'Search the whole library' })).toHaveValue(
    'hand'
  );
  expect(within(search).queryByRole('button')).toBeNull();
  expect(screen.queryByRole('button', { name: 'Search library' })).toBeNull();
  // Header graph action opens the Graph view destination.
  await user.click(within(tree).getByRole('button', { name: 'Graph view' }));
  expect(onOpen).toHaveBeenLastCalledWith({ kind: 'graph' });
  // Brain index and Recent changes are compact rows inside the scrolling tree.
  const views = within(tree).getByRole('navigation', { name: 'Library views' });
  expect(views.closest('.company-brain-tree-scroll')).not.toBeNull();
  expect(within(views).getByRole('button', { name: 'Recent changes' })).toHaveAttribute(
    'aria-current',
    'page'
  );
  expect(within(views).getByRole('button', { name: 'Brain index' })).toHaveClass(
    'company-brain-tree-page'
  );
  // Filters stay closed by default, with the applied state visible on the disclosure itself.
  const summary = within(tree).getByText('Filters', { selector: 'summary' });
  const disclosure = summary.closest('details')!;
  expect(disclosure).not.toHaveAttribute('open');
  expect(summary).toHaveTextContent('2 applied');
  expect(summary).toHaveTextContent(/Needs a home/);
  expect(within(disclosure).getByRole('combobox', { name: 'Page type' })).not.toBeVisible();
  await user.click(summary);
  expect(disclosure).toHaveAttribute('open');
  expect(within(disclosure).getByRole('combobox', { name: 'Content authority' })).toBeVisible();
  expect(within(disclosure).getByRole('button', { name: 'Needs a home' })).toHaveAttribute(
    'aria-pressed',
    'true'
  );
  await user.click(within(disclosure).getByRole('button', { name: 'Filter Playbooks' }));
  expect(onQuery).toHaveBeenLastCalledWith(
    expect.objectContaining({ filing: 'native_folder', folder: 'Playbooks' })
  );
  await user.click(within(disclosure).getByRole('button', { name: 'Clear filters' }));
  expect(onQuery).toHaveBeenLastCalledWith({
    q: 'hand',
    classification: null,
    authority: null,
    filing: null,
    folder: null,
  });
  // Counted groups state loaded counts only, and the footer carries the truthful library status.
  expect(within(tree).getAllByText('1 loaded')).toHaveLength(2);
  const footer = tree.querySelector('footer')!;
  expect(within(footer).getByRole('status')).toHaveTextContent('2 authorized pages');
  // The search row is 32px and only the tree list scrolls.
  const box = within(search).getByRole('searchbox');
  expect(box.style.height).toBe('var(--company-brain-search-height)');
  expect(css).toMatch(
    /\.company-brain-search\s*\{[^}]*--company-brain-search-height: var\(--rb-space-2xl\)/
  );
  // Disclosures keep a visible expand affordance; header actions stay compact icons.
  expect(summary.querySelector('.company-brain-disclosure-icon svg')).not.toBeNull();
  expect(
    within(tree).getByText('Concept', { selector: 'summary' }).querySelector('svg')
  ).not.toBeNull();
  expect(css).toMatch(
    /details\[open\] > summary > \.company-brain-disclosure-icon\s*\{[^}]*rotate/
  );
  expect(within(tree).getByRole('button', { name: 'Close pages' })).toHaveAttribute(
    'title',
    'Close pages'
  );
  expect(within(tree).getByRole('button', { name: 'Close pages' })).not.toHaveTextContent(
    'Close pages'
  );
  expect(within(tree).queryByRole('button', { name: 'Create page' })).toBeNull();
  expect(css).toMatch(/\.company-brain-tree\s*\{[^}]*overflow: hidden/);
  expect(css).toMatch(/\.company-brain-tree-scroll\s*\{[^}]*overflow-y: auto/);
});
it('[acceptance] keeps an open Filters disclosure bounded with many folders and a 44px touch summary', async () => {
  const entries = Array.from({ length: 12 }, (_, index) => {
    const page = readerFixture({
      pageKey: `article:folder-${index}`,
      title: `Folder page ${index}`,
    });
    page.entry.classification.filing = {
      state: 'classified',
      basis: 'native_folder',
      folder: `Folder ${String(index).padStart(2, '0')}`,
    };
    return page.entry;
  });
  render(
    <CompanyBrainTree
      catalog={catalogFixture(entries)}
      query={{ q: '' }}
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
  const user = userEvent.setup();
  const tree = screen.getByRole('complementary', { name: 'Pages' });
  const summary = within(tree).getByText('Filters', { selector: 'summary' });
  await user.click(summary);
  const disclosure = summary.closest('details')!;
  expect(disclosure).toHaveAttribute('open');
  // Every folder filter stays rendered, visible and keyboard focusable inside the bounded body.
  const body = disclosure.querySelector<HTMLElement>('.company-brain-filters-body')!;
  const folderButtons = within(disclosure).getAllByRole('button', { name: /^Filter Folder \d\d$/ });
  expect(folderButtons).toHaveLength(12);
  for (const button of folderButtons) {
    expect(body).toContainElement(button);
    expect(button).toBeVisible();
  }
  folderButtons[11].focus();
  expect(folderButtons[11]).toHaveFocus();
  // The page list and the footer status stay siblings after the disclosure, never inside it.
  const list = tree.querySelector<HTMLElement>('.company-brain-tree-scroll')!;
  const footer = tree.querySelector('footer')!;
  expect(disclosure).not.toContainElement(list);
  expect(disclosure).not.toContainElement(footer);
  expect(disclosure.compareDocumentPosition(list) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(within(footer).getByRole('status')).toHaveTextContent('12 authorized pages');
  // Layout: the open disclosure is a direct rail child that shrinks into leftover height and
  // scrolls by itself, while the page list keeps a two-row floor and the footer stays fixed.
  expect(disclosure.parentElement).toBe(tree);
  expect(list.parentElement).toBe(tree);
  expect(footer.parentElement).toBe(tree);
  const style = document.createElement('style');
  style.textContent = css;
  document.head.append(style);
  try {
    const open = getComputedStyle(disclosure);
    expect(open.flexShrink).toBe('1');
    expect(open.overflowY).toBe('auto');
    expect(getComputedStyle(list).flexGrow).toBe('1');
    expect(getComputedStyle(footer).flexShrink).toBe('0');
    await user.click(summary);
    expect(disclosure).not.toHaveAttribute('open');
    // Closed, the disclosure falls back to its fixed size and no longer scrolls.
    expect(getComputedStyle(disclosure).flexShrink).toBe('0');
    expect(getComputedStyle(disclosure).overflowY).not.toBe('auto');
  } finally {
    style.remove();
  }
  const openRule =
    /\.company-brain-tree > \.company-brain-filters\[open\]\s*\{([^}]*)\}/.exec(css)?.[1] ?? '';
  expect(openRule).toMatch(/flex: 0 1 auto/);
  expect(openRule).toMatch(/min-block-size: 0/);
  expect(openRule).toMatch(/overflow-y: auto/);
  expect(openRule).toMatch(/overscroll-behavior: contain/);
  expect(openRule).not.toMatch(/display: none|visibility: hidden/);
  // The summary stays reachable at the top of the scrolling disclosure.
  expect(css).toMatch(
    /\.company-brain-filters\[open\] > \.company-brain-filters-summary\s*\{[^}]*position: sticky;[^}]*top: 0/
  );
  // The list floor is two rows of the current pointer's row height plus its own padding.
  expect(css).toMatch(
    /\.company-brain-tree > \.company-brain-tree-scroll\s*\{[^}]*flex: 1;[^}]*min-height: calc\(var\(--company-brain-row\) \* 2 \+ var\(--rb-space-3xs\) \+ var\(--rb-space-md\)\)/
  );
  expect(css).toMatch(/\.company-brain-tree\s*\{[^}]*--company-brain-row: 28px/);
  // Touch: the Filters summary rule must reach 44px with at least the base rule's specificity,
  // declared later in the source so it wins the cascade.
  const base = css.indexOf('.company-brain-tree .company-brain-filters-summary {');
  const coarse = /@media \(pointer: coarse\) \{\s*\.company-brain-search[\s\S]*?\n\}/.exec(css);
  expect(base).toBeGreaterThan(-1);
  expect(coarse).not.toBeNull();
  expect(coarse!.index).toBeGreaterThan(base);
  expect(coarse![0]).toMatch(
    /\.company-brain-tree \.company-brain-filters-summary[^{]*\{[^}]*min-block-size: calc\(var\(--rb-space-3xl\) \+ var\(--rb-space-2xs\)\)/
  );
  expect(coarse![0]).toMatch(
    /\.company-brain-tree\s*\{\s*--company-brain-row: calc\(var\(--rb-space-3xl\) \+ var\(--rb-space-2xs\)\)/
  );
});

it('keeps the graph copy honest and the rail free of overflow and new motion', () => {
  for (const file of [
    'WikiGraph.tsx',
    'CompanyBrainContextRail.tsx',
    'WikiPanel.tsx',
    'CompanyBrainTree.tsx',
  ]) {
    const source = readFileSync(path.join(__dirname, file), 'utf8');
    expect(source).not.toMatch(/confidence/i);
    expect(source).not.toContain('Loaded graph');
    expect(source).not.toMatch(/Depth 3|depth: 3/);
  }
  const graph = css.slice(css.indexOf('/* Graph view:'));
  expect(graph.length).toBeGreaterThan(0);
  expect(graph).not.toMatch(/transition|animation/);
  // Chips wrap; a toggle row keeps its switch, text and count on one line (F2).
  expect(graph).toMatch(/\.company-brain-graph-chips\s*\{[^}]*flex-wrap: wrap/);
  expect(graph).toMatch(/\.company-brain-peek-title\s*\{[^}]*overflow-wrap: anywhere/);
  expect(graph).toMatch(
    /@media \(pointer: coarse\)\s*\{\s*\.company-brain-group\s*\{\s*min-block-size: calc\(var\(--rb-space-3xl\) \+ var\(--rb-space-2xs\)\)/
  );
  expect(graph).not.toMatch(/#[0-9a-f]{3,6}\b/i);
});
/** Every declaration block whose selector is exactly `selector`, joined in source order. */
const rule = (selector: string, source = css) =>
  [...source.replace(/\/\*[\s\S]*?\*\//g, '').matchAll(/([^{}]+)\{([^{}]*)\}/g)]
    .filter(match => match[1].trim() === selector.trim())
    .map(match => match[2])
    .join('\n');
it('draws group rows and toggle rows at the reference 13px density without native button chrome', () => {
  const group = rule('.company-brain-group');
  expect(group).toMatch(/background: none/);
  expect(group).toMatch(/border: 0/);
  expect(group).toMatch(/font: inherit/);
  expect(group).toMatch(/font-size: var\(--rb-text-sm\)/);
  expect(rule('.company-brain-group > span:not(.company-brain-graph-num)')).toMatch(/flex: 1/);
  const toggle = rule('.company-brain-graph-toggle');
  expect(toggle).toMatch(/flex-wrap: nowrap/);
  expect(toggle).toMatch(/font-size: var\(--rb-text-sm\)/);
  expect(toggle).toMatch(/cursor: pointer/);
  const text = rule('.company-brain-graph-toggle-text');
  expect(text).toMatch(/flex: 1/);
  expect(text).toMatch(/min-width: 0/);
  expect(rule('.company-brain-graph-num')).toMatch(/white-space: nowrap/);
  expect(rule('.company-brain-context > .company-brain-panel-heading')).toMatch(
    /padding: var\(--rb-space-md\) var\(--rb-space-lg\)/
  );
});
it('fits the narrow drawer to the remaining grid row with the rail as its one scroll', () => {
  const list = rule('.company-brain-graph-pages');
  expect(list).toMatch(/max-block-size: min\(50dvh, /);
  expect(list).toMatch(/overflow-y: auto/);
  expect(list).toMatch(/overscroll-behavior: contain/);
  expect(list).not.toMatch(/display: none|visibility: hidden/);
  const drawer =
    /@container company-brain \(max-width: 1100px\) \{[\s\S]*?\n\}/.exec(css)?.[0] ?? '';
  expect(drawer).not.toMatch(/100dvh/);
  // The one grid row takes the layout's remaining height, so the open rail cannot outgrow it.
  expect(rule('  .company-brain-layout', drawer)).toMatch(/grid-template-rows: minmax\(0, 1fr\)/);
  const open = rule('  .show-links .company-brain-context', drawer);
  expect(open).not.toMatch(/max-block-size/);
  expect(open).toMatch(/overflow-y: auto/);
  expect(open).toMatch(/overscroll-behavior: contain/);
  expect(rule('.company-brain-tree,\n.company-brain-context')).toMatch(/min-height: 0/);
  // Inside the drawer the page list does not scroll by itself; the rail does.
  expect(rule('  .show-links .company-brain-graph-pages', drawer)).toMatch(/max-block-size: none/);
  const heading = rule(
    '  .show-links .company-brain-context > .company-brain-panel-heading',
    drawer
  );
  expect(heading).toMatch(/position: sticky/);
  expect(heading).toMatch(/top: 0/);
  expect(heading).toMatch(
    /background: color-mix\(in srgb, var\(--rb-surface\) 62%, var\(--rb-bg\)\)/
  );
});
it('keeps each switch row at least 24px on a fine pointer and 44px on a coarse one', () => {
  expect(rule('.company-brain-graph-toggle')).toMatch(/min-block-size: var\(--rb-space-xl\)/);
  const coarse = [...css.matchAll(/@media \(pointer: coarse\) \{[\s\S]*?\n\}/g)]
    .map(match => match[0])
    .join('\n');
  expect(rule('  .company-brain-graph-toggle', coarse)).toMatch(
    /min-block-size: calc\(var\(--rb-space-3xl\) \+ var\(--rb-space-2xs\)\)/
  );
});
it('maps every group to its reference-nearest token, shared by canvas nodes and rail dots', () => {
  const expected: Record<string, string> = {
    // The six filing groups: each reuses a semantic token the palette already carries, so a
    // typed page is painted by the design system and no raw palette value enters the sheet.
    brain_company: '--rb-teal-text',
    brain_market: '--rb-info',
    brain_story: '--rb-ai',
    brain_motion: '--rb-warning',
    brain_memory: '--rb-teal-dark',
    brain_support: '--rb-success-text',
    source: '--rb-info',
    segment: '--rb-border-strong',
    role_self: '--rb-teal-text',
    role_competitor: '--rb-danger',
    role_customer: '--rb-success-text',
    role_prospect: '--rb-info',
    role_partner: '--rb-ai',
    role_other: '--rb-border-strong',
    role_none: '--rb-muted',
    person: '--rb-warning-text',
    concept: '--rb-text-body',
    fact: '--rb-teal',
    play: '--rb-ai',
    outcome: '--rb-warning',
    agent: '--rb-success',
    brief: '--rb-teal-dark',
    unclassified: '--rb-text',
  };
  for (const [type, token] of Object.entries(expected)) {
    const mapped = new RegExp(
      `\\.company-brain-group-dot\\.is-${type},\\s*\\.wiki-graph-node\\.is-${type}\\s*\\{\\s*--company-brain-group: var\\((--rb-[a-z-]+)\\);\\s*\\}`
    ).exec(css);
    expect(mapped?.[1], type).toBe(token);
    // No second, direct fill can override the shared mapping on the canvas.
    expect(css).not.toMatch(new RegExp(`\\.wiki-graph-node\\.is-${type} circle[^{]*\\{[^}]*fill:`));
  }
  expect(css).not.toMatch(/--company-brain-group: var\(--rb-orange\)/);
  // `company` is a legacy wire alias of `account`, resolved by `businessKind` before any
  // dot or node is drawn. A rule for it would be a group the rail cannot toggle; `account`
  // itself is no group either, because an organization draws in its role group.
  expect(css).not.toMatch(/\.is-account\b/);
  expect(css).not.toMatch(/\.is-company\b/);
});
/** Flat style rules with the at-rule preludes that wrap them, in source order. */
const flatRules = (source: string) => {
  const text = source.replace(/\/\*[\s\S]*?\*\//g, '');
  const rules: { selector: string; body: string; conditions: string[]; order: number }[] = [];
  const walk = (start: number, end: number, conditions: string[]) => {
    let at = start;
    while (at < end) {
      const open = text.indexOf('{', at);
      if (open < 0 || open >= end) return;
      const prelude = text.slice(at, open).trim();
      let depth = 1;
      let close = open + 1;
      for (; depth > 0; close += 1) depth += text[close] === '{' ? 1 : text[close] === '}' ? -1 : 0;
      if (prelude.startsWith('@')) walk(open + 1, close - 1, [...conditions, prelude]);
      else
        rules.push({
          selector: prelude,
          body: text.slice(open + 1, close - 1),
          conditions,
          order: rules.length,
        });
      at = close;
    }
  };
  walk(0, text.length, []);
  return rules;
};
const specificity = (selector: string) => {
  const bare = selector.replace(/:where\([^)]*\)/g, '');
  const ids = (bare.match(/#[\w-]+/g) ?? []).length;
  const classes = (bare.match(/\.[\w-]+|\[[^\]]+\]|:(?!:)[\w-]+/g) ?? []).length;
  const types = (
    bare
      .replace(/\[[^\]]+\]|\.[\w-]+|#[\w-]+|::?[\w-]+(\([^)]*\))?/g, ' ')
      .match(/[a-z][\w-]*/gi) ?? []
  ).length;
  return ids * 10_000 + classes * 100 + types;
};
/**
 * The cascaded value of `property` for `element`, as a browser would resolve it from Wiki.css
 * under exactly the `active` at-rule preludes: matching selector, then specificity, then order.
 */
const cascaded = (element: Element, property: string, active: string[]) => {
  let winner: { value: string; weight: number; order: number } | null = null;
  for (const rule of flatRules(css)) {
    if (!rule.conditions.every(condition => active.includes(condition))) continue;
    const declaration = new RegExp(`(?:^|;)\\s*${property}\\s*:\\s*([^;]+)`).exec(rule.body);
    if (!declaration) continue;
    for (const selector of rule.selector.split(',').map(part => part.trim())) {
      if (!element.matches(selector)) continue;
      const weight = specificity(selector);
      if (
        !winner ||
        weight > winner.weight ||
        (weight === winner.weight && rule.order >= winner.order)
      )
        winner = { value: declaration[1].trim(), weight, order: rule.order };
    }
  }
  return winner?.value ?? null;
};
it('resolves the open narrow drawer to one bounded scroll through the real cascade', () => {
  document.body.innerHTML = `<section class="knowledge-page"><div class="wiki company-brain show-links">
    <div class="company-brain-mobile-controls"></div><div class="company-brain-layout">
    <aside class="company-brain-context"><ul class="company-brain-graph-pages"></ul></aside></div></div></section>`;
  const brain = document.querySelector('.company-brain')!;
  const layout = document.querySelector('.company-brain-layout')!;
  const rail = document.querySelector('.company-brain-context')!;
  const list = document.querySelector('.company-brain-graph-pages')!;
  const desktop = ['@media (hover: hover) and (pointer: fine)'];
  const drawer = [
    '@container company-brain (max-width: 1100px)',
    '@container company-brain (max-width: 768px)',
    '@media (pointer: coarse)',
  ];
  for (const active of [desktop, drawer]) {
    // The Brain's own content never sets its height, so an auto-height page (the narrow
    // Knowledge layout) cannot grow past the viewport: the Brain takes the leftover space.
    expect(cascaded(brain, 'contain', active)).toBe('size');
    expect(cascaded(brain, 'display', active)).toBe('flex');
    expect(cascaded(brain, 'flex-direction', active)).toBe('column');
    expect(cascaded(brain, 'flex', active)).toBe('1');
    expect(cascaded(brain, 'min-height', active)).toBe('0');
    // The layout fills the Brain by flexing, never by a percentage of an auto height.
    expect(cascaded(layout, 'flex', active)).toBe('1 1 0');
    expect(cascaded(layout, 'min-height', active)).toBe('0');
    expect(cascaded(layout, 'height', active)).toBeNull();
    expect(cascaded(rail, 'min-height', active)).toBe('0');
    expect(cascaded(rail, 'overflow-y', active)).toBe('auto');
  }
  expect(cascaded(layout, 'grid-template-rows', drawer)).toBe('minmax(0, 1fr)');
  expect(cascaded(rail, 'max-block-size', drawer)).toBeNull();
  // In the drawer the page list must not keep the desktop cap that a later rule declares.
  expect(cascaded(list, 'max-block-size', drawer)).toBe('none');
  expect(cascaded(list, 'max-block-size', desktop)).toMatch(/^min\(50dvh, /);
  document.body.innerHTML = '';
});

describe('Company Brain library count', () => {
  it('states the listed pages once the chain is finished, so the footer agrees with the list', () => {
    const page = readerFixture();
    const other = readerFixture({ pageKey: 'article:other', title: 'Other page' });
    // A server count that disagrees with a finished chain must never contradict the list.
    const finished = catalogFixture([page.entry, other.entry]);
    finished.counts = { ...finished.counts, library_pages: 1 };
    expect(libraryCountLabel(finished)).toBe('2 authorized pages');
    expect(libraryCountLabel(catalogFixture([page.entry]))).toBe('1 authorized page');
  });
  it('states a measured count while the chain is still open, and never invents one', () => {
    const page = readerFixture();
    const measured = catalogFixture([page.entry], false);
    measured.counts = { counts_complete: true, library_pages: 7, by_authority: [] };
    expect(libraryCountLabel(measured)).toBe('7 authorized pages');
    expect(libraryCountLabel(catalogFixture([page.entry], false))).toBe(
      '1 authorized page loaded so far'
    );
    expect(libraryCountLabel(catalogFixture([], false))).toBe('Library count not yet measured');
    expect(libraryCountLabel(null)).toBe('Library count not yet measured');
  });
});

describe('Company Brain visual correction (V1-V5)', () => {
  const failed = (retry: boolean, depth: 1 | 2 = 1) =>
    ({
      phase: 'failed',
      direction: 'graph',
      depth,
      step: 'first',
      httpStatus: 502,
      attempt: retry ? 1 : 3,
      retry,
      retained: false,
    }) as const;
  it('[acceptance] V4 the Around canvas reports the typed read, never "choose a depth" for a selected depth', () => {
    const title = 'Company overview';
    expect(aroundUnloadedStatus(title, 1, false, failed(true))).toBe(
      'The recorded links around Company overview could not be loaded at depth 1. Use Retry local graph in the panel on the right.'
    );
    expect(aroundUnloadedStatus(title, 2, false, failed(false, 2))).toContain(
      'Select Depth 2 in the panel on the right to start again.'
    );
    expect(
      aroundUnloadedStatus(title, 1, false, {
        phase: 'loading',
        direction: 'graph',
        depth: 1,
        step: 'first',
      })
    ).toBe('Loading the recorded links around Company overview.');
    expect(aroundUnloadedStatus(title, 1, true, { phase: 'idle' })).toBe(
      'Loading the recorded links around Company overview.'
    );
    expect(aroundUnloadedStatus(title, 1, false, { phase: 'idle' })).toBe(
      'The recorded links around Company overview are not loaded yet. Select Depth 1 in the panel on the right to load them.'
    );
    // A failed backlinks read is not a failed Around read.
    expect(
      aroundUnloadedStatus(title, 1, false, { ...failed(true), direction: 'incoming' })
    ).toContain('are not loaded yet');
    for (const operation of [failed(true), failed(false), { phase: 'idle' } as const]) {
      expect(aroundUnloadedStatus(title, 1, false, operation)).not.toContain('Choose a depth');
    }
  });
  it('[acceptance] V1-V3 geometry rules: centred tab children, padded page links rail, launcher clearance only while it floats', () => {
    expect(css).toMatch(/\.wiki-tab\s*\{[^}]*align-items:\s*center/);
    expect(css).toMatch(/\.wiki-tab\s*\{[^}]*gap:\s*var\(--rb-space-3xs\)/);
    expect(css).toMatch(/\.wiki-tab-label\s*\{[^}]*flex:\s*1 1 auto/);
    expect(css).toMatch(/\.wiki-tab-label\s*\{[^}]*overflow:\s*hidden/);
    expect(css).toMatch(/\.wiki-tab-close\s*\{[^}]*padding:\s*0/);
    expect(css).toMatch(
      /\.company-brain-context\.has-page-links > :not\(\.company-brain-panel-heading\)\s*\{[^}]*margin-inline:\s*var\(--rb-space-lg\)/
    );
    expect(css).toMatch(/\.wiki-graph\.is-small \.wiki-graph-zoom\s*\{[^}]*flex-direction:\s*row/);
    // The clearance follows the floating launcher: absent for the header placement and a
    // hidden launcher, and smaller for the compact launcher.
    expect(css).toContain(":not([data-placement='header'], [data-visibility='hidden'])");
    expect(css).toMatch(/padding-block-end:\s*calc\(var\(--rb-space-3xl\) \* 2\)/);
    expect(css).toContain(".rb-aria-launcher[data-compact='true']");
    // No control was removed to clear the launcher and none is positioned over it.
    expect(css).not.toMatch(/\.rb-aria-launcher\s*\{[^}]*display:\s*none/);
  });
});
