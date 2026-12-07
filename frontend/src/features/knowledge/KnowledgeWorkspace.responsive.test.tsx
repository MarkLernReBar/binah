/**
 * Knowledge workspace compact-width contract.
 *
 * jsdom computes no layout, so the rules that decide the mobile composition are
 * pinned in `KnowledgeWorkspace.css` itself and the compact results list is
 * driven through the same stubbed ResizeObserver the research table uses.
 *
 * CBQA-017 (the Explore table kept 1260px desktop columns inside a 364px
 * region) and CBQA-019 (source-health rows kept an 800px desktop row) fail on
 * the unmodified stylesheet/component. CBQA-018 (the claim-detail heading
 * clipped `Open in map`) and the empty-state/metrics overlap were removed by
 * the Company Brain reader (`6be2547793b`, on 0ea8f6b59dc) and are pinned here
 * so the fragmented views cannot return.
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, waitFor } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import type { PropsWithChildren } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { KnowledgeClaim, KnowledgeSelection } from '@/data/organizationKnowledge';
import { KnowledgeContextComparison } from './KnowledgeContextComparison';

const css = readFileSync(path.join(__dirname, 'KnowledgeWorkspace.css'), 'utf8');
const managementCss = readFileSync(path.join(__dirname, 'KnowledgeManagement.css'), 'utf8');
const workspaceSource = readFileSync(path.join(__dirname, 'KnowledgeWorkspace.tsx'), 'utf8');

/** The declaration block of the one rule whose selector matches exactly. */
function declarations(selector: string, source = css): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const match = source.match(new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{([^}]*)\\}`));
  if (!match) throw new Error(`Stylesheet has no rule for ${selector}`);
  return match[1].replace(/\s+/g, ' ').trim();
}

const claims: KnowledgeClaim[] = [
  {
    claim_id: 'claim-safety',
    projection_id: 'projection-safety',
    object_type: 'company_research',
    subject_ref: 'fixture:acme',
    text: 'Escalate an unresolved safety concern before the next visit.',
    authority: { key: 'fixture_policy', type: 'deterministic_policy', version: 'v1' },
    epistemic_class: 'asserted',
    revision_number: 1,
    context_dimensions: { region: ['west'] },
    as_of: '2026-09-04T12:00:00Z',
    valid_until: null,
    evidence: [],
    contradiction_refs: [],
  },
  {
    claim_id: 'claim-renewal',
    projection_id: 'projection-renewal',
    object_type: 'company_research',
    subject_ref: 'fixture:beta',
    text: 'The renewal conversation starts after the safety audit closes.',
    authority: { key: 'fixture_policy', type: 'deterministic_policy', version: 'v1' },
    epistemic_class: 'observed',
    revision_number: 2,
    context_dimensions: {},
    as_of: '2026-09-02T12:00:00Z',
    valid_until: null,
    evidence: [],
    contradiction_refs: [],
  },
];

const selection: KnowledgeSelection = {
  mode: 'whole_brain',
  included_count: claims.length,
  excluded_count: 0,
  included_claim_ids: claims.map(claim => claim.claim_id),
  page_claim_ids: claims.map(claim => claim.claim_id),
  excluded: [],
};

function renderExplore() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: PropsWithChildren) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return render(
    <KnowledgeContextComparison
      claims={claims}
      relationships={[]}
      profiles={[]}
      selectedProfile=""
      searchDraft=""
      selection={selection}
      workspaceState=""
      onSearchDraft={vi.fn()}
      onSearch={vi.fn()}
      onClearSearch={vi.fn()}
      onSelectClaim={vi.fn()}
      onProfile={vi.fn()}
      onClearProfile={vi.fn()}
      onCompare={vi.fn()}
      onShowExcluded={vi.fn()}
      onCloseState={vi.fn()}
      pagination={{
        count: claims.length,
        returned_count: claims.length,
        page_size: 100,
        has_more: false,
        next_cursor: '',
      }}
      hasPreviousPage={false}
      onPreviousPage={vi.fn()}
      onNextPage={vi.fn()}
    />,
    { wrapper }
  );
}

describe('Knowledge Explore compact results (CBQA-017)', () => {
  const resizeObservers: Array<{ callback: ResizeObserverCallback; target?: Element }> = [];

  beforeEach(() => {
    class TestResizeObserver {
      private record: (typeof resizeObservers)[number];

      constructor(callback: ResizeObserverCallback) {
        this.record = { callback };
        resizeObservers.push(this.record);
      }
      observe(target: Element) {
        this.record.target = target;
      }
      unobserve() {}
      disconnect() {}
    }
    resizeObservers.length = 0;
    vi.stubGlobal('ResizeObserver', TestResizeObserver);
  });

  afterEach(() => vi.unstubAllGlobals());

  function resizeResults(width: number) {
    const observer = resizeObservers.find(record =>
      record.target?.hasAttribute('data-knowledge-results-measure')
    );
    if (!observer) throw new Error('knowledge results ResizeObserver was not registered');
    act(() => {
      observer.callback([{ contentRect: { width } } as ResizeObserverEntry], {} as ResizeObserver);
    });
  }

  it('swaps the desktop grid for readable claim cards inside a 364px region', async () => {
    renderExplore();
    expect(await screen.findByRole('region', { name: 'Knowledge results' })).toBeVisible();

    resizeResults(364);
    const cards = await screen.findByRole('list', { name: 'Knowledge results' });
    expect(cards).toBeVisible();
    expect(screen.queryByRole('region', { name: 'Knowledge results' })).toBeNull();
    // Every metadata label the desktop columns carry stays readable on the card.
    for (const label of ['Basis', 'Scope', 'Source', 'Last seen', 'Used'])
      expect(screen.getAllByText(label).length).toBeGreaterThan(0);

    resizeResults(1000);
    await waitFor(() =>
      expect(screen.getByRole('region', { name: 'Knowledge results' })).toBeVisible()
    );
    expect(screen.queryByRole('list', { name: 'Knowledge results' })).toBeNull();
  });

  it('pins the card composition in the stylesheet as the mobile fallback', () => {
    const card = declarations('.knowledge-claim-card > button');
    expect(card).toContain('width: 100%');
    // The claim sentence breaks instead of truncating the way a grid cell did.
    expect(declarations('.knowledge-claim-card > button strong')).toContain(
      'overflow-wrap: anywhere'
    );
    // The cards flow in one column, never the desktop grid tracks.
    expect(declarations('.knowledge-claim-cards')).toContain('flex-direction: column');
  });
});

describe('Source-health mobile rows (CBQA-019)', () => {
  it('stacks each source-health row into one column below the shell breakpoint', () => {
    const row = declarations('.knowledge-page .knowledge-source-row');
    expect(row).toContain('grid-template-columns: minmax(0, 1fr)');
    expect(row).toContain('min-width: 0');
    expect(css).toContain(".knowledge-page .knowledge-source-row > [role='cell']:nth-child(2)::before");
    expect(css).toContain("content: 'Evidence'");
  });

  it('scrolls the source-health grid rather than clipping the Recover-source action', () => {
    // CBQA-019 residual: the six-column row is 826-914px wide; between the shell's
    // narrow layout and the width where it fits, `overflow: hidden` cut the
    // rightmost cell off. The base table scrolls at every width instead.
    expect(declarations('.knowledge-source-table')).toContain('overflow: auto;');
    // The <=768 card composition keeps the action on screen: the status cell
    // wraps and its action carries a full-width cap. Removing the block reddens
    // this assertion.
    expect(css).toMatch(
      /\.knowledge-page \.knowledge-source-row > \[role='cell'\]:last-child\s*\{[^}]*flex-direction:\s*column/
    );
    expect(css).toContain(
      ".knowledge-page .knowledge-source-row > [role='cell']:last-child > button"
    );
  });
  it('separates source name text from Evidence column and left-aligns source actions', () => {
    const row = declarations('.knowledge-source-row', managementCss);
    expect(row).toContain('column-gap: var(--rb-space-md);');
    const nameCell = declarations('.knowledge-source-name', managementCss);
    expect(nameCell).toContain('min-width: 0;');
    const nameColumn = declarations('.knowledge-source-name > span:last-child', managementCss);
    expect(nameColumn).toContain('align-items: flex-start;');
  });
});

describe('Company Brain reader corrections already landed (0ea8f6b59dc)', () => {
  it('no longer renders a claim-detail heading that clips Open in map (CBQA-018)', () => {
    // 6be2547793b replaced the fragmented views; the horizontal
    // knowledge-chain-heading row and its Open in map action are gone.
    expect(workspaceSource).not.toContain('Open in map');
    expect(css).not.toContain('.knowledge-chain-heading');
  });

  it('no longer renders the Learned this week / Contested metrics beside a zero-content empty state', () => {
    // The overview summary block the empty state overlapped at 1280px with Binah
    // open was removed with the same reader replacement.
    expect(workspaceSource).not.toContain('Learned this week');
    expect(workspaceSource).not.toContain('Contested');
  });
});

describe('Knowledge page bleed is pinned to the shell gutter variables (CSS contract)', () => {
  it('takes its bleed from the gutter AppShell applies, not a fixed 32px', () => {
    // AppShell pads main 16px below the compact breakpoint and 32px above it. A fixed
    // -32px margin pushed the page 16px left and 16px past the right edge at 807px.
    const rule = declarations('.knowledge-page');
    expect(rule).toContain('margin: calc(var(--rb-main-gutter, var(--rb-space-2xl)) * -1)');
    expect(rule).toContain('width: calc(100% + (var(--rb-main-gutter, var(--rb-space-2xl)) * 2))');
    expect(rule).toContain('margin-block-end: calc(var(--rb-main-gutter-bottom');
    expect(rule).not.toContain('margin: calc(var(--rb-space-2xl) * -1)');
  });
});
