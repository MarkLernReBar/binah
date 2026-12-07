import { describe, expect, it } from 'vitest';

import { extractWikiAliases, parseWikiInlines, parseWikiMarkdown } from './wikiMarkdown';

describe('parseWikiInlines', () => {
  it('splits text, wiki links, code, and emphasis without touching order', () => {
    expect(parseWikiInlines('See [[Pricing]] and `code` with **bold** and *em*')).toEqual([
      { type: 'text', value: 'See ' },
      { type: 'wikiLink', alias: 'Pricing' },
      { type: 'text', value: ' and ' },
      { type: 'code', value: 'code' },
      { type: 'text', value: ' with ' },
      { type: 'strong', value: 'bold' },
      { type: 'text', value: ' and ' },
      { type: 'emphasis', value: 'em' },
    ]);
  });

  it('keeps literal brackets that are not wiki links', () => {
    expect(parseWikiInlines('array[0] stays literal')).toEqual([
      { type: 'text', value: 'array[0] stays literal' },
    ]);
  });

  it('cleans clipped trailing [[wikilink and **bold markers on truncated lines without altering literal text', () => {
    expect(parseWikiInlines('Asked for [[Regional Ops…')).toEqual([
      { type: 'text', value: 'Asked for Regional Ops…' },
    ]);
    expect(parseWikiInlines('Asked for [[regional-ops|Regional…')).toEqual([
      { type: 'text', value: 'Asked for Regional…' },
    ]);
    expect(parseWikiInlines('Asked for [[regional-ops|…')).toEqual([
      { type: 'text', value: 'Asked for regional-ops…' },
    ]);
    expect(parseWikiInlines('Asked for [[Regional Ops]…')).toEqual([
      { type: 'text', value: 'Asked for Regional Ops…' },
    ]);
    expect(parseWikiInlines('Asked for [[…')).toEqual([
      { type: 'text', value: 'Asked for…' },
    ]);
    expect(parseWikiInlines('Decision recorded. **…')).toEqual([
      { type: 'text', value: 'Decision recorded.…' },
    ]);
    expect(parseWikiInlines('See [[Pricing]] **…')).toEqual([
      { type: 'text', value: 'See ' },
      { type: 'wikiLink', alias: 'Pricing' },
      { type: 'text', value: '…' },
    ]);
    expect(parseWikiInlines('**[[Pricing]] is the primary owner…')).toEqual([
      { type: 'wikiLink', alias: 'Pricing' },
      { type: 'text', value: ' is the primary owner…' },
    ]);
    expect(parseWikiInlines('**[[Regional Ops…')).toEqual([
      { type: 'text', value: 'Regional Ops…' },
    ]);
    expect(parseWikiInlines('2 * 3…')).toEqual([{ type: 'text', value: '2 * 3…' }]);
    // Non-truncated lines keep unclosed literal delimiters untouched.
    expect(parseWikiInlines('Literal [[unclosed and **unclosed')).toEqual([
      { type: 'text', value: 'Literal [[unclosed and **unclosed' },
    ]);
  });
});

describe('parseWikiMarkdown', () => {
  it('reads headings, paragraphs, lists, and quotes into blocks', () => {
    const blocks = parseWikiMarkdown(
      '# Title\n\nLead paragraph.\n\n- one\n- two\n\n1. first\n\n> quoted'
    );
    expect(blocks.map(block => block.type)).toEqual([
      'heading',
      'paragraph',
      'list',
      'list',
      'quote',
    ]);
    const lists = blocks.filter(block => block.type === 'list');
    expect(lists[0]).toMatchObject({ ordered: false });
    expect(lists[1]).toMatchObject({ ordered: true });
  });

  it('parses wiki links inside list items', () => {
    const [block] = parseWikiMarkdown('- Confirm [[Globex]] fit');
    expect(block).toMatchObject({ type: 'list' });
    if (block.type !== 'list') throw new Error('expected list');
    expect(block.items[0]).toEqual([
      { type: 'text', value: 'Confirm ' },
      { type: 'wikiLink', alias: 'Globex' },
      { type: 'text', value: ' fit' },
    ]);
  });
});

describe('extractWikiAliases', () => {
  it('collects aliases in source order and trims them', () => {
    expect(extractWikiAliases('a [[ Pricing ]] b [[Missing Page]] [[Pricing]]')).toEqual([
      'Pricing',
      'Missing Page',
      'Pricing',
    ]);
  });
});