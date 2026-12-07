import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { CompanyBrainTree } from './CompanyBrainTree';
import {
  BRAIN_PAGE_TYPES,
  catalogFixture,
  readerFixture,
  typedEntry,
} from './companyBrainReaderFixtures';
import { catalogEntrySchema, type CatalogEntry, type CatalogQuery } from './wikiCatalogContracts';
import { entryGroup } from './WikiGraph';

/** The groups the tree renders, in document order, with their loaded counts. */
function renderedGroups(): Array<{ group: string; count: string }> {
  return [...document.querySelectorAll<HTMLElement>('summary.company-brain-tree-group')].map(
    summary => ({
      // The disclosure icon is a span; the group name is the summary's own text node.
      group: [...summary.childNodes]
        .filter(node => node.nodeType === Node.TEXT_NODE)
        .map(node => node.textContent ?? '')
        .join('')
        .trim(),
      count: (summary.querySelector('.company-brain-tree-count')?.textContent ?? '').trim(),
    })
  );
}
/** A plain page of a named kind, for the legacy side of a mixed library. */
function kindPage(
  key: string,
  title: string,
  type: CatalogEntry['classification']['type']
): CatalogEntry {
  const entry = readerFixture({ pageKey: key, title }).entry;
  return catalogEntrySchema.parse({
    ...entry,
    classification: { ...entry.classification, type },
  });
}

function organization(
  key: string,
  title: string,
  roles?: Array<{ role: string; status: 'accepted' | 'proposed' }>,
  filing: CatalogEntry['classification']['filing'] = {
    state: 'classified',
    folder: null,
    basis: 'domain_identity',
  },
  type: CatalogEntry['classification']['type'] = 'account'
): CatalogEntry {
  const entry = readerFixture({ pageKey: key, title }).entry;
  return catalogEntrySchema.parse({
    ...entry,
    classification: {
      ...entry.classification,
      type,
      filing,
      ...(roles ? { roles: roles.map(row => ({ ...row, valid_from: null, valid_to: null })) } : {}),
    },
  });
}

function renderTree(entries: CatalogEntry[], onQuery = vi.fn(), query: CatalogQuery = {}) {
  render(
    <CompanyBrainTree
      catalog={catalogFixture(entries)}
      query={query}
      search=""
      onSearch={() => undefined}
      collapsed={[]}
      onCollapsed={() => undefined}
      onContinueFacets={() => undefined}
      busy={false}
      error=""
      onQuery={onQuery}
      onContinue={() => undefined}
      onOpen={() => undefined}
      onClose={() => undefined}
    />
  );
}

describe('the library tree groups organizations by role', () => {
  it('lists Buildium under Competitors, the tenant under Self, and role-less pages under Organizations', () => {
    renderTree([
      organization('brain:buildium', 'Buildium', [{ role: 'competitor', status: 'accepted' }]),
      organization('brain:us', 'Our Company', [
        { role: 'competitor', status: 'accepted' },
        { role: 'self', status: 'accepted' },
      ]),
      organization('brain:maybe', 'Maybe Co', [{ role: 'customer', status: 'proposed' }]),
      organization('brain:legacy', 'Legacy Co', undefined, undefined, 'company'),
    ]);
    const group = (label: string) =>
      screen.getByText(label, { selector: '.company-brain-tree-group-title, summary, h3, span' });
    expect(
      within(group('Competitors').closest<HTMLElement>('li, section, div')!).getByText('Buildium')
    ).toBeVisible();
    expect(
      within(group('Self').closest<HTMLElement>('li, section, div')!).getByText('Our Company')
    ).toBeVisible();
    const needs = group('Organizations').closest<HTMLElement>('li, section, div')!;
    expect(within(needs).getByText('Maybe Co')).toBeVisible();
    expect(within(needs).getByText('Legacy Co')).toBeVisible();
    expect(screen.queryByText('Account')).toBeNull();
    expect(screen.queryByText('Accounts')).toBeNull();
  });

  it('groups organizations by role while retaining the original folder filter', () => {
    const onQuery = vi.fn();
    renderTree(
      [
        organization(
          'brain:foldered',
          'Foldered Co',
          [{ role: 'competitor', status: 'accepted' }],
          {
            state: 'classified',
            folder: 'Rivals',
            basis: 'native_folder',
          }
        ),
        organization(
          'brain:homeless',
          'Homeless Co',
          [{ role: 'competitor', status: 'accepted' }],
          {
            state: 'needs_home',
            folder: null,
            basis: 'not_recorded',
          }
        ),
      ],
      onQuery
    );
    fireEvent.click(screen.getByRole('button', { name: 'Filter Rivals' }));
    expect(screen.getAllByText('Needs a home').length).toBeGreaterThan(0);
    expect(screen.getByText('Competitors')).toBeVisible();
    expect(onQuery).toHaveBeenCalledWith({ filing: 'native_folder', folder: 'Rivals' });
  });

  it('resolves the same group for the tree and the graph', () => {
    const entry = organization('brain:buildium', 'Buildium', [
      { role: 'competitor', status: 'accepted' },
    ]);
    expect(entryGroup(entry)).toBe('role_competitor');
  });
});

describe('the library tree groups typed pages by their filing group', () => {
  it('lists the six filing groups first, in order, with loaded counts, then today’s groups', () => {
    renderTree([
      kindPage('article:pricing', 'Pricing', 'concept'),
      typedEntry(BRAIN_PAGE_TYPES[1]),
      typedEntry(BRAIN_PAGE_TYPES[0]),
      kindPage('article:who', 'Who we serve', 'segment'),
    ]);
    // Company and Market are the only typed groups present; the type-named groups keep the
    // order they already had, after the typed ones.
    expect(renderedGroups()).toEqual([
      { group: 'Company', count: '1 loaded' },
      { group: 'Market', count: '1 loaded' },
      { group: 'Concept', count: '1 loaded' },
      { group: 'Segment', count: '1 loaded' },
    ]);
    expect(screen.queryByText('Unclassified')).toBeNull();
  });

  it('shows the page type where a legacy row shows the content authority', () => {
    renderTree([
      typedEntry(BRAIN_PAGE_TYPES[1], { title: 'Ideal customer profile' }),
      kindPage('article:pricing', 'Pricing', 'concept'),
    ]);
    const market = screen.getByText('Market').closest('details')!;
    const row = within(market).getByRole('button', { name: /Ideal customer profile/ });
    expect(within(row).getByText('ICP', { selector: 'small' })).toBeVisible();
    expect(within(row).queryByText('Recorded knowledge')).toBeNull();
    const concepts = screen.getByText('Concept').closest('details')!;
    expect(within(concepts).getByText('Recorded knowledge')).toBeVisible();
  });

  it('keeps a typed page in its group even when a folder would otherwise file it', () => {
    // The backend records a folder whenever one exists, so this is the ordinary corpus case,
    // not a corner: a typed page filed in a folder must still draw in its filing group.
    renderTree([
      typedEntry(BRAIN_PAGE_TYPES[1], {
        filing: { state: 'classified', folder: 'markets', basis: 'native_folder' },
      }),
    ]);
    expect(renderedGroups()).toEqual([{ group: 'Market', count: '1 loaded' }]);
    expect(screen.queryByText('markets')).toBeNull();
  });

  it('never lists a typed page under a needs-a-home section', () => {
    renderTree([typedEntry(BRAIN_PAGE_TYPES[1])]);
    // The Filters control is labelled "Needs a home" too; only the sections matter here.
    expect(renderedGroups()).toEqual([{ group: 'Market', count: '1 loaded' }]);
    expect(renderedGroups().some(row => row.group === 'Needs a home')).toBe(false);
  });

  it('places a page that is both a segment-typed page and a Market page type in Market', () => {
    renderTree([typedEntry(BRAIN_PAGE_TYPES[1], { businessType: 'segment' })]);
    expect(renderedGroups()).toEqual([{ group: 'Market', count: '1 loaded' }]);
    expect(screen.queryByText('Segment')).toBeNull();
  });

  it('humanizes canonical native folder slugs in filter labels, applied summary, and tree groups while sending the raw slug', () => {
    const onQuery = vi.fn();
    const baseEntry = typedEntry(BRAIN_PAGE_TYPES[1]);
    const entry = {
      ...baseEntry,
      classification: {
        ...baseEntry.classification,
        brain_type: undefined,
        type: 'concept' as const,
        filing: {
          state: 'classified' as const,
          folder: 'customers-and-icp',
          basis: 'native_folder' as const,
        },
      },
    };
    renderTree([entry], onQuery, {
      classification: null,
      authority: null,
      filing: 'native_folder',
      folder: 'customers-and-icp',
    });
    expect(renderedGroups()).toEqual([{ group: 'Customers and ICP', count: '1 loaded' }]);
    const filterButton = screen.getByRole('button', { name: 'Filter Customers and ICP' });
    expect(filterButton).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Filter customers-and-icp' })).toBeNull();
    expect(screen.getByText('Customers and ICP', { selector: '.company-brain-filters-names' })).toBeInTheDocument();
    fireEvent.click(filterButton);
    expect(onQuery).toHaveBeenCalledWith(
      expect.objectContaining({ filing: 'native_folder', folder: 'customers-and-icp' })
    );
  });
});
