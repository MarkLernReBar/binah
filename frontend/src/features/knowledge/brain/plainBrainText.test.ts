import { describe, expect, it } from 'vitest';
import { plainClaimText, plainProposalTitle, plainSourceRef } from './plainBrainText';

describe('plain review text', () => {
  it('turns machine source references into short phrases', () => {
    expect(plainSourceRef('aria-chat:user:8:2026-10-30:Requested by Robert for team review.')).toBe(
      'Aria conversation, Oct 30 · Requested by Robert for team review.'
    );
    expect(
      plainSourceRef('dreaming:unlinked_accepted_pages:brain_links:2026-10-31:2026-10-31')
    ).toBe('Nightly check, Oct 31');
    expect(plainSourceRef('brain_page_unlinked:note-reply-sla-d13dcf')).toBe(
      'Nightly check of page links'
    );
  });

  it('names a page a teammate added instead of showing the key', () => {
    expect(plainSourceRef('add-knowledge:user:8:2026-10-30')).toBe('Added by a teammate, Oct 30');
  });

  it('passes unknown references through unchanged', () => {
    expect(plainSourceRef('https://example.com/policy')).toBe('https://example.com/policy');
  });

  it('removes internal surface names from titles', () => {
    expect(plainProposalTitle('Noticed: accepted pages with no links in brain_links')).toBe(
      'Noticed: accepted pages with no links in the Brain’s links'
    );
    expect(plainProposalTitle('Noticed: capacity over target in capacitor')).toBe(
      'Noticed: capacity over target in capacitor'
    );
  });

  it('removes slugs and the machine reference list from claim text', () => {
    expect(
      plainClaimText('Accepted page note-reply-sla-d13dcf (Reply SLA) has no link to any page.')
    ).toBe('The page “Reply SLA” has no link to any page.');
    expect(
      plainClaimText('It is wrong. Computed from: brain_page_unlinked:a, brain_page_unlinked:b.')
    ).toBe('It is wrong.');
  });
});
