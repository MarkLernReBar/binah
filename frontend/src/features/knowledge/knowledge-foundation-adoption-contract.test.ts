import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
const page = readFileSync(path.join(__dirname, 'KnowledgeWorkspace.tsx'), 'utf8');
const navigation = readFileSync(path.join(__dirname, 'wiki/companyBrainReaderState.ts'), 'utf8');
const css = readFileSync(path.join(__dirname, 'wiki/Wiki.css'), 'utf8');
describe('Company Brain foundation adoption', () => {
  it('uses canonical controls and governed semantic colors', () => {
    expect(page).toContain("from '@/design-system'");
    expect(page).not.toMatch(/design-system\/components\//);
    expect(css).toContain('var(--rb-surface)');
    expect(css).toContain('var(--rb-border)');
    expect(css).not.toMatch(/#[0-9a-f]{3,8}\b/i);
  });
  it('retains legacy selectors while making management secondary', () => {
    for (const key of ['view', 'profile', 'claim', 'candidate', 'identity_review'])
      expect(page).toContain(`'${key}'`);
    for (const key of ['wiki_subject', 'claim', 'brain_slug', 'revision'])
      expect(navigation).toContain(`'${key}'`);
    expect(page).toContain('Manage knowledge');
    expect(page).not.toContain('OverviewPanel');
    expect(page).not.toContain('MapPanel');
  });
});
