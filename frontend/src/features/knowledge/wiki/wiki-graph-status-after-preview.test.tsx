/**
 * Sweep P1-10 (VISUAL-SWEEP-2026-10-27.md): "Loading the graph... 3 s" persisted beside a graph
 * that had already drawn. The first view (the preview) paints while the library walk keeps
 * reading, but the status row still said "Loading the graph" because the walk had no nodes yet.
 * Once the first view is drawn the honest state is that more pages are loading.
 */
import { act, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { KnowledgePage } from '../KnowledgeWorkspace';
import { graphPreviewFixture, readerHarness } from './companyBrainReaderFixtures';
import * as wikiCatalogAdapter from './wikiCatalogAdapter';

describe('Company Brain graph status after the first view has drawn (sweep P1-10)', () => {
  it('says more pages are loading, not that the graph is loading, once the preview is drawn', async () => {
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiGraphPreview').mockResolvedValue(
      graphPreviewFixture(
        [
          { id: 'article:alpha', kind: 'concept', label: 'Alpha' },
          { id: 'article:beta', kind: 'concept', label: 'Beta' },
        ],
        [{ src: 'article:alpha', dst: 'article:beta', kind: 'links_to' }]
      )
    );
    // The walk never answers, so the graph stays loading while its first view is on screen.
    vi.spyOn(wikiCatalogAdapter, 'fetchWikiLibraryGraph').mockImplementation(
      () => new Promise(() => undefined)
    );
    render(<KnowledgePage />, readerHarness('/knowledge?reader=graph'));

    await act(async () => {
      await Promise.resolve();
    });
    expect(await screen.findByRole('img', { name: /First view of|Graph of/ })).toBeInTheDocument();
    expect(screen.getByText(/Loading more pages/)).toBeInTheDocument();
    expect(screen.queryByText(/Loading the graph/)).toBeNull();
  });
});
