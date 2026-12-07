import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';

import { parseBrainProposalPreview } from './brainPreviewParser';
import {
  BRAIN_PAGE_TYPE_KEYS,
  type BrainClaimSnapshot,
  type BrainPageSnapshot,
  type BrainSourceState,
  type BrainPageType,
  type BrainProposalPreview,
} from './brainContracts';

const PAGE_ID = '11111111-1111-4111-8111-111111111111';
const CLAIM_ID = '22222222-2222-4222-8222-222222222222';
const EDIT_ID = '33333333-3333-4333-8333-333333333333';
const REVISION_ID = '44444444-4444-4444-8444-444444444444';
const BASE_CLAIM_ID = '55555555-5555-4555-8555-555555555555';
const TOKEN = `bp1:${'a'.repeat(64)}`;
const WHEN = '2026-10-11T20:21:00Z';

/** The 11 keys the review path understood before typed pages existed; all must keep working. */
const LEGACY_KEYS = [
  'index',
  'company',
  'segment',
  'account',
  'person',
  'concept',
  'fact',
  'play',
  'outcome',
  'source',
  'agent',
];

const proposedClaim: BrainClaimSnapshot = {
  claim_id: CLAIM_ID,
  text: 'Owners of 20-200 truck shops buy on uptime.',
  source_ref: 'native:proposal/full/reference',
  observed_at: WHEN,
  confidence: 'high',
};
const existingClaim: BrainClaimSnapshot = {
  claim_id: BASE_CLAIM_ID,
  text: 'Existing exact claim',
  source_ref: 'native:existing/reference',
  observed_at: WHEN,
  confidence: 'high',
};
const baseClaimSnapshot: BrainPageSnapshot = {
  page_type: 'concept',
  title: 'Existing page',
  body: 'Existing body',
  as_of: WHEN,
  claims: [existingClaim],
};

/** A complete new-page proposal for one page type, exactly as the server sends it. */
function newPagePreview(pageType: BrainPageType): BrainProposalPreview {
  return {
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: {
      kind: 'page',
      page_id: PAGE_ID,
      page_slug: `page-${pageType}`,
      proposal_id: PAGE_ID,
      with_claims: true,
    },
    proposer: { actor_ref: 'aria:writer', kind: 'agent', proposed_at: WHEN },
    reason: null,
    base: { kind: 'absent', version: 0, revision_id: null, content: null },
    proposed: {
      page_type: pageType,
      title: `Proposed ${pageType}`,
      body: `Full typed body for ${pageType}`,
      as_of: WHEN,
      claims: [proposedClaim],
    },
    deferred_claims: [],
    diff: {
      title_changed: true,
      body_changed: true,
      title_unified: `- \n+ Proposed ${pageType}`,
      body_unified: `- \n+ Full typed body for ${pageType}`,
      claims_added: [CLAIM_ID],
      claims_removed: [],
    },
    preview_token: TOKEN,
  };
}

/** An edit preview whose reviewed base revision carries the typed page type. */
function typedEditPreview(pageType: BrainPageType): BrainProposalPreview {
  return {
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: {
      kind: 'edit',
      page_id: PAGE_ID,
      page_slug: `page-${pageType}`,
      proposal_id: EDIT_ID,
      with_claims: null,
    },
    proposer: { actor_ref: 'user:12', kind: null, proposed_at: WHEN },
    reason: 'Tighten the wording.',
    base: {
      kind: 'revision',
      version: 4,
      revision_id: REVISION_ID,
      content: { ...baseClaimSnapshot, page_type: pageType },
    },
    proposed: { ...baseClaimSnapshot, page_type: pageType, title: 'Retitled page' },
    deferred_claims: [],
    diff: {
      title_changed: true,
      body_changed: false,
      title_unified: '- Existing page\n+ Retitled page',
      body_unified: '',
      claims_added: [],
      claims_removed: [],
    },
    preview_token: TOKEN,
  };
}

/** A claim preview whose reviewed base revision carries the typed page type. */
function typedClaimPreview(pageType: BrainPageType): BrainProposalPreview {
  return {
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: {
      kind: 'claim',
      page_id: PAGE_ID,
      page_slug: `page-${pageType}`,
      proposal_id: CLAIM_ID,
      with_claims: null,
    },
    proposer: { actor_ref: null, kind: null, proposed_at: WHEN },
    reason: null,
    base: {
      kind: 'revision',
      version: 4,
      revision_id: REVISION_ID,
      content: { ...baseClaimSnapshot, page_type: pageType },
    },
    proposed: {
      ...baseClaimSnapshot,
      page_type: pageType,
      claims: [existingClaim, proposedClaim],
    },
    deferred_claims: [],
    diff: {
      title_changed: false,
      body_changed: false,
      title_unified: '',
      body_unified: '',
      claims_added: [CLAIM_ID],
      claims_removed: [],
    },
    preview_token: TOKEN,
  };
}

const repoRoot = path.resolve(__dirname, '../../../../..');
const modelsPath = path.join(repoRoot, 'backend/organization_knowledge/models.py');

/** The quoted keys of the server's `BRAIN_PAGE_TYPES` tuple, in its own order. */
function serverPageTypeKeys(): string[] {
  const source = readFileSync(modelsPath, 'utf8');
  const tuple = source.match(/^BRAIN_PAGE_TYPES\b[^=\n]*=\s*\(([\s\S]*?)\n\)/m);
  if (!tuple) throw new Error('BRAIN_PAGE_TYPES not found in the backend models module');
  return [...tuple[1]!.matchAll(/\(\s*"([a-z0-9-]+)"\s*,\s*"[^"\n]*"\s*\)/g)].map(m => m[1]!);
}

/**
 * The server's keys, not the client's: a page type the client forgot must fail here
 * before it reaches a person's review panel.
 */
const SERVER_PAGE_TYPE_KEYS = serverPageTypeKeys();

describe('the page-type vocabulary is the server vocabulary', () => {
  it('mirrors BRAIN_PAGE_TYPES key for key, so a server-side addition fails here first', () => {
    const server = SERVER_PAGE_TYPE_KEYS;
    expect(server.length).toBeGreaterThan(0);
    expect([...server].sort()).toEqual([...BRAIN_PAGE_TYPE_KEYS].sort());
  });

  it('derives BRAIN_PAGE_TYPE_KEYS from that tuple rather than a second hand-kept list', () => {
    const source = readFileSync(modelsPath, 'utf8');
    // Loose on the comprehension's spelling, strict on the tuple being its only source.
    expect(source).toMatch(/^BRAIN_PAGE_TYPE_KEYS\s*=\s*frozenset\([^)]*in BRAIN_PAGE_TYPES\)/m);
  });

  it('lists every key once, typed and legacy alike', () => {
    expect(new Set(BRAIN_PAGE_TYPE_KEYS).size).toBe(BRAIN_PAGE_TYPE_KEYS.length);
    expect(BRAIN_PAGE_TYPE_KEYS.filter(key => !LEGACY_KEYS.includes(key)).length).toBeGreaterThan(
      0
    );
    for (const legacy of LEGACY_KEYS) expect(BRAIN_PAGE_TYPE_KEYS).toContain(legacy);
  });
});

describe('every page type the server sends can be previewed', () => {
  it.each(SERVER_PAGE_TYPE_KEYS)('parses a new-page proposal of type %s', pageType => {
    const preview = parseBrainProposalPreview(newPagePreview(pageType as BrainPageType), {
      kind: 'page',
      page_id: PAGE_ID,
      with_claims: true,
    });
    expect(preview.proposed.page_type).toBe(pageType);
  });

  it.each(SERVER_PAGE_TYPE_KEYS)('parses an edit proposal against a %s base revision', pageType => {
    const preview = parseBrainProposalPreview(typedEditPreview(pageType as BrainPageType), {
      kind: 'edit',
      page_id: PAGE_ID,
      edit_id: EDIT_ID,
    });
    expect(preview.base.kind === 'revision' && preview.base.content.page_type).toBe(pageType);
  });

  it.each(SERVER_PAGE_TYPE_KEYS)('parses a claim proposal against a %s base revision', pageType => {
    const preview = parseBrainProposalPreview(typedClaimPreview(pageType as BrainPageType), {
      kind: 'claim',
      page_slug: `page-${pageType}`,
      claim_id: CLAIM_ID,
    });
    expect(preview.proposed.page_type).toBe(pageType);
  });
});

describe('an unlisted page type is still a protocol error', () => {
  it.each(['', 'ICP', 'icp ', ' icp', 'icp-', 'not-a-type', 'factual', 'ICP-2026'])(
    'refuses %j as a proposed page type',
    pageType => {
      const preview = newPagePreview('icp') as Record<string, unknown>;
      (preview.proposed as Record<string, unknown>).page_type = pageType;
      expect(() =>
        parseBrainProposalPreview(preview, { kind: 'page', page_id: PAGE_ID, with_claims: true })
      ).toThrow('Brain response: preview.proposed.page_type is invalid');
    }
  );
});

function sourceEdit() {
  const preview = typedEditPreview('concept');
  return {
    ...preview,
    base: {
      ...preview.base,
      content: { ...baseClaimSnapshot, source_state: null as BrainSourceState | null },
    },
    proposed: {
      ...preview.proposed,
      as_of: '2026-03-06T00:00:00.123456+00:00',
      source_state: {
        as_of: '2026-03-06T00:00:00.123456Z',
        source_refs: [
          'legacy',
          { url: 'https://example.test/source', data: [null, true, 1, { nested: 'value' }] },
        ],
        confidence: 'unverified',
        last_verified: null,
        review_ttl: 90,
      },
    },
  };
}
const editSelection = { kind: 'edit' as const, page_id: PAGE_ID, edit_id: EDIT_ID };

describe('governed source snapshot contract', () => {
  it('preserves a source-aware edit and honest legacy null base', () => {
    const wire = sourceEdit();
    expect(parseBrainProposalPreview(wire, editSelection)).toEqual(wire);
  });
});

describe('source provenance validation and authority regression', () => {
  it.each(['brain-proposal-preview.v1', 'brain-proposal-preview.v2'] as const)(
    'keeps %s wire strings, equivalent offsets and legacy absence',
    schema => {
      const wire = sourceEdit();
      const business_metadata = {
        schema_version: 1 as const,
        type: 'voice-and-rules' as const,
        owner: 'Test',
        sources: [],
        confidence: 'unverified' as const,
        last_verified: null,
        review_ttl: null,
        visibility: 'org' as const,
        supersedes: null,
      };
      const payload = {
        ...wire,
        schema_version: schema,
        base: { ...wire.base, content: { ...baseClaimSnapshot, business_metadata } },
        proposed: { ...wire.proposed, business_metadata },
      };
      payload.proposed.source_state.as_of = '2026-03-05T19:00:00.123456-05:00';
      const parsed = parseBrainProposalPreview(payload, editSelection);
      expect(parsed.proposed).toEqual(payload.proposed);
      expect(parsed.base).toEqual(payload.base);
      expect(
        parsed.base.kind === 'revision' && Object.hasOwn(parsed.base.content, 'source_state')
      ).toBe(false);
    }
  );

  it.each(['', 'human-stated', 'agent-inferred', 'unverified'])(
    'preserves source confidence %j and nullable metadata without a TTL cap',
    confidence => {
      const wire = sourceEdit();
      const source_state = {
        ...wire.proposed.source_state,
        confidence,
        source_refs: null,
        review_ttl: 4000,
      };
      const parsed = parseBrainProposalPreview(
        { ...wire, proposed: { ...wire.proposed, source_state } },
        editSelection
      );
      expect(parsed.proposed.source_state).toEqual(source_state);
      expect(parsed.proposed.claims[0].confidence).toBe('high');
    }
  );

  it('accepts a consistent populated base and nullable TTL with a real leap-day verification date', () => {
    const wire = sourceEdit();
    const source_state = {
      ...wire.proposed.source_state,
      as_of: WHEN,
      review_ttl: null,
      last_verified: '2024-02-29',
    };
    wire.base.content.source_state = source_state as BrainSourceState;
    const parsed = parseBrainProposalPreview(wire, editSelection);
    expect(parsed.base).toEqual(wire.base);
  });

  const malformed: Array<[string, Record<string, unknown>]> = [
    ['naive timestamp', { as_of: '2026-03-06T00:00:00' }],
    ['calendar rollover', { as_of: '2026-02-30T00:00:00Z' }],
    ['non leap date', { last_verified: '2026-02-29' }],
    ['date with time', { last_verified: WHEN }],
    ['date wrong type', { last_verified: 1 }],
    ['claim confidence', { confidence: 'high' }],
    ['unknown confidence', { confidence: 'verified' }],
    ['null confidence', { confidence: null }],
    ['zero TTL', { review_ttl: 0 }],
    ['negative TTL', { review_ttl: -1 }],
    ['fraction TTL', { review_ttl: 1.5 }],
    ['string TTL', { review_ttl: '90' }],
    ['infinite TTL', { review_ttl: Infinity }],
    ['nonlist refs', { source_refs: {} }],
    ['null ref element', { source_refs: [null] }],
    ['number ref element', { source_refs: [3] }],
    ['array ref element', { source_refs: [[]] }],
    ['non JSON object value', { source_refs: [{ value: undefined }] }],
    ['unknown outer key', { verified: true }],
    ['typo key', { review_ttl_days: 90 }],
    ['microsecond mismatch', { as_of: '2026-03-06T00:00:00.123457Z' }],
    ['different instant', { as_of: '2026-03-06T00:00:00.123456+01:00' }],
  ];
  it.each(malformed)('refuses %s', (_name, fields) => {
    const wire = sourceEdit();
    Object.assign(wire.proposed.source_state, fields);
    expect(() => parseBrainProposalPreview(wire, editSelection)).toThrow();
  });
  it.each(['as_of', 'source_refs', 'confidence', 'last_verified', 'review_ttl'])(
    'requires source field %s',
    field => {
      const wire = sourceEdit();
      Reflect.deleteProperty(wire.proposed.source_state, field);
      expect(() => parseBrainProposalPreview(wire, editSelection)).toThrow();
    }
  );
  it.each(['2026-02-30T00:00:00.123456Z', '2026-03-06T00:00:00.123457Z'])(
    'rejects malformed/inconsistent snapshot date %s',
    as_of => {
      const wire = sourceEdit();
      wire.proposed.as_of = as_of;
      expect(() => parseBrainProposalPreview(wire, editSelection)).toThrow();
    }
  );
  it('rejects a base source date inconsistent with the base snapshot', () => {
    const wire = sourceEdit();
    const payload = {
      ...wire,
      base: {
        ...wire.base,
        content: { ...wire.base.content, source_state: wire.proposed.source_state },
      },
    };
    expect(() => parseBrainProposalPreview(payload, editSelection)).toThrow();
  });
  it.each([null, undefined])(
    'refuses date evolution with ordinary source state %s',
    source_state => {
      const wire = sourceEdit();
      expect(() =>
        parseBrainProposalPreview(
          { ...wire, proposed: { ...wire.proposed, source_state } },
          editSelection
        )
      ).toThrow();
      const ordinary = typedEditPreview('concept');
      expect(parseBrainProposalPreview(ordinary, editSelection)).toEqual(ordinary);
    }
  );
  it('does not authorize a claim date change via source state', () => {
    const wire = typedClaimPreview('concept');
    const edited = sourceEdit().proposed;
    expect(() =>
      parseBrainProposalPreview(
        {
          ...wire,
          proposed: { ...wire.proposed, as_of: edited.as_of, source_state: edited.source_state },
        },
        { kind: 'claim', page_slug: 'page-concept', claim_id: CLAIM_ID }
      )
    ).toThrow();
  });
  it.each([
    [
      'page type',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.proposed.page_type = 'icp';
      },
    ],
    [
      'claim attributes',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.proposed.claims = [{ ...existingClaim, confidence: 'low' }];
      },
    ],
    [
      'claim membership',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.proposed.claims = [];
      },
    ],
    [
      'base version',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.base.version = 0;
      },
    ],
    [
      'token',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.preview_token = 'invalid';
      },
    ],
    [
      'edit identity',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.target.proposal_id = CLAIM_ID;
      },
    ],
    [
      'page identity',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.target.page_id = CLAIM_ID;
      },
    ],
    [
      'diff',
      (wire: ReturnType<typeof sourceEdit>) => {
        wire.diff.body_changed = true;
      },
    ],
  ] as const)('retains %s protection on a source-aware edit', (_name, mutate) => {
    const wire = sourceEdit();
    mutate(wire);
    expect(() => parseBrainProposalPreview(wire, editSelection)).toThrow();
  });
});
