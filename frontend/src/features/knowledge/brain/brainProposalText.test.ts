import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

import {
  ACTOR_ROLE_NAMES,
  acceptLabel,
  acceptSentence,
  acceptingLabel,
  bodyComparisonNote,
  comparisonLines,
  factSourceWords,
  oneLineSummary,
  plainReaderText,
  proposalProvenance,
  titleChangeSentence,
} from './brainProposalText';
import type { BrainProposalPreview } from './brainContracts';

const target = { page_id: 'page-1', page_slug: 'mike-cfo', proposal_id: 'proposal-1' };
const snapshot = {
  page_type: 'person' as const,
  title: 'Mike',
  body: '',
  as_of: '2026-11-07T23:04:59.693165+00:00',
  claims: [],
};

describe('plain words for stored Brain text', () => {
  it('strips markdown and wiki-link marks without touching the words', () => {
    expect(plainReaderText('## Unknowns\n\nMike at [[PMI]] works with **Kyle Woolaver**.')).toBe(
      'Unknowns Mike at PMI works with Kyle Woolaver.'
    );
    expect(plainReaderText('- one\n1. two\n> three')).toBe('one two three');
    expect(plainReaderText('Uses `Yardi` daily')).toBe('Uses Yardi daily');
  });

  it('keeps the first sentence, and cuts a long one at a word boundary', () => {
    expect(oneLineSummary('Mike is the CFO. He joined in 2019.')).toBe('Mike is the CFO.');
    const long = `${'word '.repeat(40)}end`;
    const summary = oneLineSummary(long);
    expect(summary.endsWith('…')).toBe(true);
    expect(summary.length).toBeLessThanOrEqual(141);
    expect(summary).not.toContain('wor…');
  });

  it('reads a machine check as an automatic check and a document as its own words', () => {
    expect(factSourceWords('brain_page_unlinked:mike-cfo')).toBe('automatic check');
    expect(factSourceWords('dreaming:observation-1:2026-11-06')).toBe('automatic check');
    expect(factSourceWords('word:918273')).toBe('automatic check');
    expect(factSourceWords('word:discovery-call-notes')).toBe('automatic check');
    // The note writer stamps `add-knowledge:user:<pk>:<date>` (brain_note_views.py:81).
    expect(factSourceWords('add-knowledge:user:8:2026-11-03')).toBe('Added by a teammate, Nov 3');
    expect(factSourceWords('')).toBe('not recorded');
  });
});

describe('where a proposal came from', () => {
  it('names the client a Brain migration came from, as data', () => {
    expect(proposalProvenance({ kind: 'system', ref: 'brain-bundle:acme_financial:abc' })).toBe(
      'Imported with the Acme Financial Brain migration'
    );
    expect(
      proposalProvenance({ kind: 'system', ref: 'brain-bundle:acme_financial:deadbeef' })
    ).toBe('Imported with the Acme Financial Brain migration');
  });

  it('puts a resolved name before any role word', () => {
    expect(proposalProvenance({ kind: 'member', ref: 'user:12', name: 'Dana Reed' })).toBe(
      'Suggested by Dana Reed'
    );
  });

  it('never calls an unnamed teammate or an agent "the system"', () => {
    expect(proposalProvenance({ ref: 'user:12', name: 'Owner not recorded' })).toBe(
      'Suggested by a teammate'
    );
    expect(proposalProvenance({ ref: 'aria:writer' })).toBe('Suggested by Aria');
    expect(proposalProvenance({ kind: 'agent' })).toBe('Suggested by an agent');
    expect(proposalProvenance({ kind: 'system', ref: 'system:dreaming' })).toBe(
      'Suggested by the system'
    );
  });

  it('never reads the server’s own role label as a person’s name', () => {
    // `brain_owners.owner_names` answers with these three labels for non-people; the same field
    // carries a teammate's real name, so each label has to be recognised before it is read as one.
    expect(proposalProvenance({ ref: 'agent:researcher', name: 'An automated process' })).toBe(
      'Suggested by an agent'
    );
    expect(proposalProvenance({ ref: 'aria:writer', name: 'Aria' })).toBe('Suggested by Aria');
    // A teammate may be called Aria; the role labels only describe non-user references.
    expect(proposalProvenance({ ref: 'user:44', name: 'Aria' })).toBe('Suggested by Aria');
    expect(proposalProvenance({ ref: 'user:44', name: 'Brain maintenance' })).toBe(
      'Suggested by Brain maintenance'
    );
    expect(proposalProvenance({ ref: 'system:dreaming', name: 'Brain maintenance' })).toBe(
      'Suggested by the system'
    );
  });

  it('filters exactly the role labels the backend resolves', () => {
    const repoRoot = path.resolve(__dirname, '../../../../..');
    const source = readFileSync(
      path.join(repoRoot, 'backend/organization_knowledge/brain_owners.py'),
      'utf8'
    );
    const block = source.match(/_NON_PEOPLE\s*=\s*\{([^}]*)\}/);
    if (!block) throw new Error('_NON_PEOPLE not found in brain_owners');
    const backend = new Set([...block[1]!.matchAll(/:\s*"([^"]+)"/g)].map(match => match[1]!));
    expect([...ACTOR_ROLE_NAMES].sort()).toEqual([...backend].sort());
  });
});

describe('what accepting does, in one sentence', () => {
  const preview = (kind: 'page' | 'claim' | 'edit'): BrainProposalPreview => ({
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: { ...target, kind, with_claims: kind === 'page' } as BrainProposalPreview['target'],
    proposer: { actor_ref: null, kind: null, proposed_at: snapshot.as_of },
    reason: null,
    base: { kind: 'absent', version: 0, revision_id: null, content: null },
    proposed: snapshot,
    deferred_claims: [],
    diff: {
      title_changed: true,
      body_changed: true,
      title_unified: '',
      body_unified: '',
      claims_added: [],
      claims_removed: [],
    },
    preview_token: 'bp1:token',
  });

  it('adds a page, replaces a page, or adds a fact — and says which', () => {
    expect(acceptSentence(preview('page'))).toBe(
      'Accepting publishes this page in your Company Brain. Readers can find it, and Binah can cite it in answers.'
    );
    expect(acceptSentence(preview('edit'))).toBe(
      'Accepting replaces the current version of this page with this one.'
    );
    expect(acceptSentence(preview('claim'))).toBe('Accepting adds this fact to Mike.');
    expect(acceptLabel('page')).toBe('Accept page');
    expect(acceptLabel('edit')).toBe('Accept change');
    expect(acceptLabel('claim')).toBe('Accept fact');
    expect(acceptingLabel('page')).toBe('Accepting page…');
  });
});

describe('a body change a person can read', () => {
  it('marks added and removed words inside a changed line', () => {
    const lines = comparisonLines('Mike owns finance.', 'Mike owns all finance.').filter(
      line => line.kind === 'changed'
    );
    const segments = lines[0]!.segments;
    expect(segments.map(segment => segment.kind)).toContain('added');
    expect(segments.map(segment => segment.kind)).toContain('same');
    expect(segments.some(segment => segment.text.includes('all'))).toBe(true);
  });

  it('keeps unchanged lines whole and marks a removed line', () => {
    const lines = comparisonLines('first\nsecond', 'first\nthird');
    expect(lines[0]).toEqual({ kind: 'same', segments: [{ kind: 'same', text: 'first' }] });
    expect(lines[1]!.kind).toBe('changed');
  });

  it('says in words when only the whitespace moved', () => {
    expect(bodyComparisonNote('same', 'same')).toBe('The text is unchanged.');
    expect(bodyComparisonNote('a\r\nb', 'a\nb')).toBe('Only the line endings changed.');
    expect(bodyComparisonNote('a  ', 'a')).toBe('Only trailing whitespace changed.');
    expect(bodyComparisonNote('a', 'b')).toBeNull();
  });

  it('states the title change as yes/no in a sentence', () => {
    expect(titleChangeSentence('Pricing rules', 'Pricing rules')).toBe('The title is unchanged.');
    expect(titleChangeSentence('Pricing rules', 'Pricing policy')).toBe(
      'The title changes from “Pricing rules” to “Pricing policy”.'
    );
  });
});
