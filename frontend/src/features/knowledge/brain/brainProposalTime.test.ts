import { describe, expect, it } from 'vitest';

import { proposedAtLabel } from './brainProposalReview';

// The vitest unit project pins TZ=America/New_York, so every assertion names its
// zone explicitly instead of inheriting the host's.

describe('proposedAtLabel', () => {
  it('reads the wire instant as a person reads it, in the viewer’s display zone', () => {
    expect(proposedAtLabel('2026-11-07T23:04:59.693165+00:00', 'UTC')).toBe(
      'Nov 7, 2026, 11:04 PM UTC'
    );
    expect(proposedAtLabel('2026-11-07T23:04:59.693165+00:00', 'America/New_York')).toBe(
      'Nov 7, 2026, 6:04 PM ET'
    );
  });

  it('never shows the raw ISO string, and never invents a date', () => {
    const labelled = proposedAtLabel('2026-11-07T23:04:59.693165+00:00', 'UTC');
    expect(labelled).not.toContain('T23:04');
    expect(labelled).not.toContain('+00:00');
    expect(proposedAtLabel('not-a-time', 'UTC')).toBe('Not recorded');
    expect(proposedAtLabel('', 'UTC')).toBe('Not recorded');
    expect(proposedAtLabel(undefined, 'UTC')).toBe('Not recorded');
  });
});
