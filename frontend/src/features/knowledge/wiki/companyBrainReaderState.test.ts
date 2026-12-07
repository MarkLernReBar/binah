import { describe, expect, it } from 'vitest';
import { FIXTURE_DATE, FIXTURE_ID, FIXTURE_ID2, readerFixture } from './companyBrainReaderFixtures';
import {
  appendWindow,
  validateSelectedPage,
  selectedKnowledgeDocument,
  destinationFromParams,
  destinationParams,
  PREVIEW_CODE_POINTS,
  previewExcerpt,
  safeReaderReturn,
  type PageDestination,
} from './companyBrainReaderState';
import { readerPageSchema, type ReaderPage } from './wikiCatalogContracts';

describe('Company Brain navigation and content windows', () => {
  it('opens a bare native UUID from an existing citation in the catalog', () => {
    expect(destinationFromParams(new URLSearchParams({ page: FIXTURE_ID }))).toMatchObject({
      kind: 'page', pageKey: `brain:${FIXTURE_ID}`,
    });
  });
  it('FR16 keeps immutable revisions and metadata only through URL round trip', () => {
    const destination: PageDestination = {
      kind: 'page',
      pageKey: `brain:${FIXTURE_ID}`,
      revision: { kind: 'native', page_id: FIXTURE_ID, revision_id: FIXTURE_ID, version: 4 },
      focusClaim: null,
    };
    const params = destinationParams(destination);
    expect(destinationFromParams(params)).toEqual(destination);
    expect(params.toString()).not.toMatch(/scope_token|cursor|markdown|body_hash/);
  });
  it.each(['derived', 'native_unversioned', 'accepted_set'])(
    'rejects %s as replayable history rather than falling back to current',
    kind => {
      expect(() =>
        destinationFromParams(
          new URLSearchParams({ page: 'a', revision: JSON.stringify({ kind }) })
        )
      ).toThrow();
    }
  );
  it.each([
    'https://external.example/x',
    '//external.example/knowledge',
    '/command-center/settings',
    '/knowledge?revision=invalid',
  ])('rejects unsafe or malformed Manage return %s', value => {
    expect(safeReaderReturn(value)).toEqual({ kind: 'graph' });
  });
  it('preserves legacy subject and claim resolution without title-derived keys', () => {
    expect(
      destinationFromParams(new URLSearchParams({ wiki_subject: 'literal-slug' }))
    ).toMatchObject({ kind: 'page', pageKey: 'literal-slug', addressKind: 'wiki_subject' });
    expect(destinationFromParams(new URLSearchParams({ claim: FIXTURE_ID }))).toMatchObject({
      pageKey: FIXTURE_ID,
      addressKind: 'claim_revision',
    });
  });
  it('FR14 appends Unicode code-point fragments once despite different window hashes', () => {
    const first = readerFixture({ text: 'A😀', complete: false });
    const second = readerFixture({ text: 'é', index: 1, start: 2, complete: true });
    const initial = appendWindow(null, first);
    const full = appendWindow(initial, second);
    expect(full.page.content).toMatchObject({
      markdown: 'A😀é',
      markdown_span: { start: 0, end: 4, complete: true },
    });
    expect(full.windows).toHaveLength(2);
    expect(full.windows[0].state.body_hash).not.toBe(full.windows[1].state.body_hash);
    expect(appendWindow(full, second)).toBe(full);
  });
  it.each([1, 3])('FR14 refuses a code-point gap/reorder at %i', start => {
    expect(() =>
      appendWindow(
        appendWindow(null, readerFixture({ text: '😀x', complete: false })),
        readerFixture({ text: 'bad', index: 1, start })
      )
    ).toThrow();
  });
  it('FR14 refuses changed composition, conflicting duplicate and wrong first window', () => {
    const first = readerFixture({ complete: false });
    const initial = appendWindow(null, first);
    expect(() => appendWindow(null, readerFixture({ index: 1 }))).toThrow();
    expect(() =>
      appendWindow(initial, {
        ...first,
        read_state: { ...first.read_state, body_hash: 'different' },
      })
    ).toThrow();
    expect(() =>
      appendWindow(
        initial,
        readerFixture({
          index: 1,
          revision: { kind: 'article', subject_key: first.entry.page_key, revision_number: 2 },
        })
      )
    ).toThrow();
  });
  it('accepted-set composition uses the full hash, not the per-window revision IDs', () => {
    const make = (index: number, id: string): ReaderPage =>
      readerFixture({
        pageKey: 'company:example',
        index,
        text: 'fact',
        revision: {
          kind: 'accepted_set',
          page_key: 'company:example',
          current_revision_ids: [id],
          revision_set_hash: 'whole-composition',
          truncated: true,
        },
        complete: index === 1,
      });
    const first = make(0, FIXTURE_ID);
    const next = make(1, '22222222-2222-4222-8222-222222222222');
    if (next.content.kind === 'accepted_claims') {
      next.content.statements[0].revision.revision_id = '22222222-2222-4222-8222-222222222222';
      next.content.statements[0].citation.revision_id = '22222222-2222-4222-8222-222222222222';
    }
    expect(
      appendWindow(appendWindow(null, first), readerPageSchema.parse(next)).windows
    ).toHaveLength(2);
  });
  it('keeps native body and claims while reason-only windows append exact whitespace', () => {
    const revision = {
      kind: 'native' as const,
      page_id: FIXTURE_ID,
      revision_id: FIXTURE_ID,
      version: 1,
    };
    const first = readerFixture({
      pageKey: `brain:${FIXTURE_ID}`,
      revision,
      text: 'body',
      complete: false,
    });
    if (first.content.kind !== 'native_brain') throw new Error('fixture');
    first.content.markdown_span.complete = true;
    const second = readerFixture({
      pageKey: first.entry.page_key,
      revision,
      index: 1,
      text: '',
      start: 4,
    });
    if (second.content.kind !== 'native_brain') throw new Error('fixture');
    second.content.revision_reason = {
      text: ' 😀\nreason ',
      text_span: { start: 0, end: 10, complete: true },
    };
    const full = appendWindow(appendWindow(null, first), readerPageSchema.parse(second));
    expect(full.page.content).toMatchObject({
      markdown: 'body',
      revision_reason: { text: ' 😀\nreason ' },
    });
  });
});

it('round trips an exact claim alias plus its selected immutable revision', () => {
  const selected = {
    kind: 'page' as const,
    pageKey: FIXTURE_ID,
    addressKind: 'claim_revision' as const,
    revision: { kind: 'accepted_claim' as const, revision_id: FIXTURE_ID },
    focusClaim: FIXTURE_ID,
  };
  expect(destinationFromParams(destinationParams(selected))).toEqual(selected);
});

describe('Graph view URL grammar and preview text', () => {
  const page = { kind: 'page' as const, pageKey: 'article:a', revision: null, focusClaim: null };
  it.each([
    ['', { kind: 'graph' }, ''],
    ['reader=index', { kind: 'index' }, 'reader=index'],
    ['reader=recent', { kind: 'recent' }, 'reader=recent'],
    ['reader=graph', { kind: 'graph' }, ''],
    ['view=map', { kind: 'graph' }, ''],
    ['page=article%3Aa', page, 'page=article%3Aa'],
  ] as const)('parses "%s" and serializes it back canonically', (query, destination, back) => {
    const parsed = destinationFromParams(new URLSearchParams(query));
    expect(parsed).toEqual(destination);
    expect(destinationParams(parsed).toString()).toBe(back);
  });
  it('keeps an explicit index return as index and sends everything unusable to Graph view', () => {
    expect(safeReaderReturn(null)).toEqual({ kind: 'graph' });
    expect(safeReaderReturn('/knowledge')).toEqual({ kind: 'graph' });
    expect(safeReaderReturn('/knowledge?reader=index')).toEqual({ kind: 'index' });
    expect(safeReaderReturn('/knowledge?page=a&revision=%7B')).toEqual({
      kind: 'graph',
    });
  });
  it('still refuses a revision without a page', () => {
    expect(() =>
      destinationFromParams(
        new URLSearchParams({
          revision: JSON.stringify({ kind: 'article', subject_key: 'a', revision_number: 1 }),
        })
      )
    ).toThrow();
  });
  it('previews authored and native text with wikilink labels and no bold markers', () => {
    expect(previewExcerpt(readerFixture({ text: 'See [[Pricing]] and [[a|the **plan**]].' }))).toBe(
      'See Pricing and the plan.'
    );
    const native = readerFixture({
      pageKey: `brain:${FIXTURE_ID}`,
      revision: { kind: 'native', page_id: FIXTURE_ID, revision_id: FIXTURE_ID, version: 1 },
      text: '**Owned** by [[Sales]]',
    });
    expect(previewExcerpt(native)).toBe('Owned by Sales');
  });
  it('previews the first accepted statement and the first governed slot with text', () => {
    const claims = readerFixture({
      pageKey: 'company:a',
      revision: {
        kind: 'accepted_set',
        page_key: 'company:a',
        current_revision_ids: [FIXTURE_ID],
        revision_set_hash: 'a',
        truncated: false,
      },
      text: 'Median time to close is ten weeks.',
    });
    expect(previewExcerpt(claims)).toBe('Median time to close is ten weeks.');
    const document = readerFixture({
      pageKey: 'playbook:a',
      revision: {
        kind: 'document',
        subject_key: 'playbook:a',
        document_kind: 'playbook',
        revision: 1,
      },
      text: 'Run the renewal play.',
    });
    if (document.content.kind !== 'governed_document') throw new Error('fixture');
    document.content.slots.unshift({ key: 'empty', text: null, text_span: null, citations: [] });
    expect(previewExcerpt(document)).toBe('Run the renewal play.');
  });
  it('says there is no preview text when the first window holds none', () => {
    expect(previewExcerpt(readerFixture({ text: '' }))).toBeNull();
    expect(
      previewExcerpt(
        readerFixture({
          pageKey: 'view:a',
          revision: { kind: 'derived', scope_token: 'token', as_of: FIXTURE_DATE },
        })
      )
    ).toBeNull();
  });
  it('cuts at 180 code points without splitting an emoji and marks the cut', () => {
    const text = `${'a'.repeat(179)}😀😀tail`;
    const excerpt = previewExcerpt(readerFixture({ text }))!;
    expect([...excerpt]).toHaveLength(PREVIEW_CODE_POINTS + 1);
    expect(excerpt.endsWith('a😀…')).toBe(true);
    expect(previewExcerpt(readerFixture({ text: 'a'.repeat(180) }))).toBe('a'.repeat(180));
  });
  it('marks an incomplete first window with an ellipsis even when it is short', () => {
    expect(previewExcerpt(readerFixture({ text: 'Opening words', complete: false }))).toBe(
      'Opening words…'
    );
  });
  it('cleans clipped wikilinks and bold markers in partial windows, claims, and pre-truncated summaries', () => {
    expect(
      previewExcerpt(readerFixture({ text: 'Asked for [[target-key|Display', complete: false }))
    ).toBe('Asked for Display…');
    expect(
      previewExcerpt(readerFixture({ text: 'Asked for [[target-key|', complete: false }))
    ).toBe('Asked for target-key…');
    expect(
      previewExcerpt(readerFixture({ text: 'Decision recorded. **…', complete: true }))
    ).toBe('Decision recorded.…');
    expect(
      previewExcerpt(readerFixture({ text: 'Asked for [[Regional Ops…', complete: true }))
    ).toBe('Asked for Regional Ops…');
    expect(
      previewExcerpt(readerFixture({ text: 'See [[a|the **plan**]]', complete: true }))
    ).toBe('See the plan');
    expect(
      previewExcerpt(readerFixture({ text: '[[  ', complete: false }))
    ).toBeNull();
    expect(
      previewExcerpt(readerFixture({ text: '**', complete: false }))
    ).toBeNull();

    const claims = readerFixture({
      pageKey: 'claims:a',
      revision: {
        kind: 'accepted_set',
        page_key: 'claims:a',
        current_revision_ids: [FIXTURE_ID],
        revision_set_hash: 'a',
        truncated: false,
      },
      text: 'Targets **[[icp|Enterprise Ops',
      complete: false,
    });
    expect(previewExcerpt(claims)).toBe('Targets Enterprise Ops…');

    // Avoid double ellipsis when already ending in …
    expect(
      previewExcerpt(readerFixture({ text: 'Already clipped…', complete: false }))
    ).toBe('Already clipped…');
  });
});

describe('revision-pinned reader admission', () => {
  const pageKey = `brain:${FIXTURE_ID}`;
  const revision = { kind: 'native' as const, page_id: FIXTURE_ID, revision_id: FIXTURE_ID, version: 1 };
  const successor = { ...revision, revision_id: FIXTURE_ID2, version: 2 };
  const selected: PageDestination = { kind: 'page', pageKey, revision, focusClaim: null };
  const latest = () => readerFixture({ pageKey, revision });
  const older = () => {
    const page = readerFixture({ pageKey, revision, historical: true });
    page.current_revision = successor;
    page.read_state.current_revision = successor;
    page.links.read_state = page.read_state;
    return readerPageSchema.parse(page);
  };
  it('accepts the exact pinned revision when it remains current', () => {
    expect(() => validateSelectedPage(selected, readerPageSchema.parse(latest()))).not.toThrow();
  });
  it('publishes the same exact pinned-current document to shared selection', () => {
    const page = latest();
    expect(selectedKnowledgeDocument(selected, {
      status: 'delivery_complete', document: appendWindow(null, page), message: '', busy: false,
    })).toMatchObject({ status: 'visible', documentId: pageKey, revision, readState: page.read_state });
  });
  it('accepts the exact older pinned revision with current visibility', () => {
    expect(() => validateSelectedPage(selected, older())).not.toThrow();
  });
  it('keeps unpinned reads current', () => {
    expect(() => validateSelectedPage({ ...selected, revision: null }, latest())).not.toThrow();
    expect(() => validateSelectedPage({ ...selected, revision: null }, older())).toThrow('reader.selection');
  });
  it('rejects another page and a current successor substituted for the pin', () => {
    expect(() => validateSelectedPage({ ...selected, pageKey: `brain:${FIXTURE_ID2}` }, latest())).toThrow('reader.selection');
    expect(() => validateSelectedPage(selected, readerFixture({ pageKey, revision: successor }))).toThrow('reader.selection');
  });
  it('keeps strict current temporal and revision binding checks before selection', () => {
    const page = latest();
    page.current_revision = successor;
    page.read_state.current_revision = successor;
    page.links.read_state = page.read_state;
    expect(readerPageSchema.safeParse(page).success).toBe(false);
    const wrongMode = latest();
    wrongMode.mode = 'historical';
    expect(readerPageSchema.safeParse(wrongMode).success).toBe(false);
  });
});
