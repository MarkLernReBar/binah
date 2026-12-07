import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

import {
  BRAIN_TYPE_GROUPS,
  BRAIN_TYPE_LABELS,
  brainGroupLabel,
  brainTypeGroup,
  brainTypeLabel,
} from './brainPageTypes';

const repoRoot = path.resolve(__dirname, '../../../../..');
const modelsPath = path.join(repoRoot, 'backend/organization_knowledge/models.py');
const businessPagesPath = path.join(repoRoot, 'backend/organization_knowledge/business_pages.py');

/** The server's `BRAIN_PAGE_TYPES` pairs, in its own order: the label authority. */
function serverPageTypes(): Array<[string, string]> {
  const source = readFileSync(modelsPath, 'utf8');
  const tuple = source.match(/^BRAIN_PAGE_TYPES\b[^=\n]*=\s*\(([\s\S]*?)\n\)/m);
  if (!tuple) throw new Error('BRAIN_PAGE_TYPES not found in the backend models module');
  return [...tuple[1]!.matchAll(/\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*\)/g)].map(match => [
    match[1]!,
    match[2]!,
  ]);
}

/**
 * The group each page type files under, read out of the one catalog the server has.
 *
 * Two shapes in `PAGE_CATALOG` carry the same fact: a direct entry (`"decision": ("Memory",
 * "log")`) and a comprehension block (a group literal followed by `for key in (...)`). Both are
 * parsed here, so the test reads the backend's own source rather than a second hand-kept list.
 */
function serverCatalogGroups(): Map<string, string> {
  const source = readFileSync(businessPagesPath, 'utf8');
  const start = source.indexOf('PAGE_CATALOG: dict[str, tuple[str, str]] = {');
  if (start < 0) throw new Error('PAGE_CATALOG not found in the business pages module');
  const end = source.indexOf('\n}', start);
  const block = source.slice(start, end < 0 ? undefined : end);
  const groups = new Map<string, string>();
  for (const match of block.matchAll(/"([a-z-]+)":\s*\("(\w+)",\s*"\w+"\)/g)) {
    groups.set(match[1]!, match[2]!.toLowerCase());
  }
  const literal = /\("(\w+)",\s*"\w+"\)/g;
  const marks = [...block.matchAll(literal)];
  marks.forEach((mark, index) => {
    const from = (mark.index ?? 0) + mark[0].length;
    const next = marks[index + 1];
    const to = next?.index ?? block.length;
    // A direct entry's key sits immediately before its group literal, so trim it: decision is a
    // Memory page that happens to follow the Motion block, not a Motion one.
    const slice = block.slice(from, to).replace(/"([a-z-]+)":\s*$/, '');
    if (!/for key in \(/.test(slice)) return;
    for (const key of slice.matchAll(/"([a-z-]+)"/g)) {
      groups.set(key[1]!, mark[1]!.toLowerCase());
    }
  });
  return groups;
}

describe('Brain page type labels', () => {
  it('mirrors BRAIN_PAGE_TYPES label for label, so a server-side rename fails here first', () => {
    expect(Object.entries(BRAIN_TYPE_LABELS)).toEqual(serverPageTypes());
  });

  it('files exactly the 27 catalogued types into the six groups the server declares', () => {
    expect(new Map(Object.entries(BRAIN_TYPE_GROUPS))).toEqual(serverCatalogGroups());
  });

  it('groups nothing it cannot name, and names all 37 types', () => {
    expect(Object.keys(BRAIN_TYPE_LABELS)).toHaveLength(37);
    expect(Object.keys(BRAIN_TYPE_GROUPS)).toHaveLength(27);
    for (const key of Object.keys(BRAIN_TYPE_GROUPS)) {
      expect(Object.hasOwn(BRAIN_TYPE_LABELS, key)).toBe(true);
    }
  });

  it('answers in the reader’s words, and answers nothing for a key it does not know', () => {
    expect(brainTypeLabel('icp')).toBe('ICP');
    expect(brainTypeLabel('talk-track')).toBe('Talk Track');
    expect(brainTypeLabel('person')).toBe('Person');
    expect(brainTypeGroup('icp')).toBe('market');
    expect(brainTypeGroup('decision')).toBe('memory');
    expect(brainTypeGroup('person')).toBeNull();
    expect(brainTypeGroup('account')).toBeNull();
    expect(brainTypeLabel('not-a-type')).toBeNull();
    expect(brainTypeGroup('not-a-type')).toBeNull();
    expect(brainGroupLabel('support')).toBe('Support');
  });
});
