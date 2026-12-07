import { describe, expect, it, vi } from 'vitest';

import * as apiClient from '@/data/apiClient';
import { ApiClientError } from '@/data/apiClient';
import {
  articleSubjectKeyFromTitle,
  collectSubjectSlugs,
  fetchWikiIndex,
  isArticleShell,
  joinSentences,
  parseWikiArticlePayload,
  parseWikiIndexPayload,
  parseWikiPagePayload,
  resolveSubjectSlug,
  subjectSlugForKey,
  wikiReadErrorCopy,
  wikiSaveErrorCopy,
} from './wikiAdapter';

const ARTICLE_ENVELOPE = {
  kind: 'wiki_article',
  subject_key: 'article:acme-onboarding',
  title: 'Acme Onboarding',
  body: 'Intro with [[Pricing]].',
  links: [{ subject_key: 'claim_type:pricing', display_name: 'Pricing', exists: true }],
  node_id: null,
  snapshot_as_of: null,
  receipt: { receipt_id: 'r-1' },
};

describe('parseWikiArticlePayload', () => {
  it('reads the pinned wiki_article envelope, receipt included', () => {
    expect(parseWikiArticlePayload(ARTICLE_ENVELOPE)).toMatchObject({
      kind: 'wiki_article',
      subject_key: 'article:acme-onboarding',
      title: 'Acme Onboarding',
      body: 'Intro with [[Pricing]].',
      links: [{ subject_key: 'claim_type:pricing', display_name: 'Pricing', exists: true }],
      node_id: null,
      snapshot_as_of: null,
      receipt: { receipt_id: 'r-1' },
    });
  });

  it('fails loud on a malformed article rather than casting', () => {
    expect(() =>
      parseWikiArticlePayload({ ...ARTICLE_ENVELOPE, links: [{ display_name: 'Pricing' }] })
    ).toThrow(/links\[0\]\.subject_key/);
    expect(() => parseWikiArticlePayload({ ...ARTICLE_ENVELOPE, kind: 'entity' })).toThrow(
      /expected kind "wiki_article"/
    );
  });
});

describe('parseWikiPagePayload', () => {
  it('accepts the claim-page shared shell', () => {
    const payload = parseWikiPagePayload({
      kind: 'concept',
      subject_key: 'claim_type:account_state',
      node_id: 'node-1',
      claims_truncated: false,
      claims: [],
      relationships: { in: [], out: [] },
      contradictions_and_invalidations: [],
      unknowns: { claim_types: [] },
      snapshot_as_of: '2026-09-27',
      identity: { display_name: 'Account state', claim_type: 'account_state' },
      freshness: {
        oldest_claim_as_of: null,
        newest_claim_as_of: null,
        stale_claim_types: [],
      },
    });
    expect(payload.kind).toBe('concept');
  });

  it('names the widening seam for unknown kinds instead of guessing', () => {
    expect(() =>
      parseWikiPagePayload({ kind: 'wiki_zettel', subject_key: 'article:z', title: 'Z', body: '', links: [] })
    ).toThrow(/unknown page kind "wiki_zettel"/);
  });

  it('fails loud when the shared shell is missing fields', () => {
    expect(() => parseWikiPagePayload({ kind: 'entity', subject_key: 'e' })).toThrow(
      /claims_truncated/
    );
  });
});

describe('parseWikiIndexPayload', () => {
  it('accepts wiki_article subjects and rejects unknown node kinds', () => {
    const payload = parseWikiIndexPayload({
      snapshot_id: 's-1',
      snapshot_as_of: '2026-09-27',
      subjects: [
        {
          node_id: 'n-1',
          kind: 'wiki_article',
          subject_key: 'article:a',
          display_name: 'A',
          cluster: 'articles',
          claim_count: 0,
        },
      ],
      pagination: { offset: 0, limit: 50, has_more: false },
    });
    expect(payload.subjects[0].kind).toBe('wiki_article');
    expect(() =>
      parseWikiIndexPayload({
        snapshot_id: 's-1',
        snapshot_as_of: '2026-09-27',
        subjects: [
          {
            node_id: 'n-1',
            kind: 'wiki_zettel',
            subject_key: 'z',
            display_name: 'Z',
            cluster: 'z',
            claim_count: 0,
          },
        ],
        pagination: { offset: 0, limit: 50, has_more: false },
      })
    ).toThrow(/unknown node kind "wiki_zettel"/);
  });

  it('passes kind filter query parameter in fetchWikiIndex when requested', async () => {
    const spy = vi.spyOn(apiClient, 'requestJson').mockResolvedValueOnce({
      snapshot_id: 's-1',
      snapshot_as_of: '2026-09-27',
      subjects: [],
      pagination: { offset: 0, limit: 50, has_more: false },
    });
    await fetchWikiIndex({ offset: 0, limit: 50, kind: 'wiki_article' });
    expect(spy).toHaveBeenCalledWith(
      '/organization-knowledge/wiki/index/?limit=50&kind=wiki_article'
    );
    spy.mockRestore();
  });
});

describe('isArticleShell', () => {
  it('reads the never-404 empty shell as absent, not as an existing page', () => {
    expect(
      isArticleShell({
        kind: 'wiki_article',
        subject_key: 'article:missing-page',
        title: '',
        body: '',
        links: [],
        node_id: null,
        snapshot_as_of: null,
      })
    ).toBe(true);
    expect(
      isArticleShell({
        kind: 'wiki_article',
        subject_key: 'article:missing-page',
        title: 'article:missing-page',
        body: '',
        links: [],
        node_id: null,
        snapshot_as_of: null,
      })
    ).toBe(true);
  });

  it('reads saved articles and snapshot pages as material', () => {
    expect(
      isArticleShell({
        kind: 'wiki_article',
        subject_key: 'article:saved',
        title: 'Saved page',
        body: '',
        links: [],
        node_id: null,
        snapshot_as_of: null,
      })
    ).toBe(false);
    expect(
      isArticleShell({
        kind: 'wiki_article',
        subject_key: 'article:body-only',
        title: '',
        body: 'notes',
        links: [],
        node_id: null,
        snapshot_as_of: null,
      })
    ).toBe(false);
  });
});

describe('articleSubjectKeyFromTitle', () => {
  it('derives a bare canonical slug and never an empty key', () => {
    expect(articleSubjectKeyFromTitle('Renewal Playbook')).toBe('renewal-playbook');
    expect(articleSubjectKeyFromTitle('  Acme — Onboarding (v2)  ')).toBe('acme-onboarding-v2');
    expect(articleSubjectKeyFromTitle('!!!')).toBe('untitled');
  });
});
describe('wiki-subject-slugs.v1 (docs/contracts/organization-knowledge/wiki-subject-slugs.md)', () => {
  it('maps every wire namespace to its kind-qualified slug', () => {
    expect(subjectSlugForKey('claim_type:account_state')).toBe('concept-account-state');
    expect(subjectSlugForKey('claim_type:objection_handling')).toBe('concept-objection-handling');
    expect(subjectSlugForKey('object_type:account')).toBe('cluster-account');
    expect(subjectSlugForKey('entity:account:acme-industrial')).toBe('entity-acme-industrial');
    expect(subjectSlugForKey('entity:account:entity:account:acct-1')).toBe('entity-acct-1');
    expect(subjectSlugForKey('entity:competitor:shopmonkey')).toBe('entity-shopmonkey');
    expect(subjectSlugForKey('playbook:competitor-displacement')).toBe(
      'playbook-competitor-displacement'
    );
  });

  it('derives brief slugs from the display name, stripping the motion-brief lead-in', () => {
    expect(
      subjectSlugForKey(
        'motion_brief:3114d23e-5402-4836-a325-38b51138c39a',
        'Motion brief — Dallas post-event follow-up'
      )
    ).toBe('motion-brief-dallas-post-event-follow-up');
    expect(
      subjectSlugForKey(
        'motion_brief:3114d23e-5402-4836-a325-38b51138c39a',
        'Dallas post-event follow-up'
      )
    ).toBe('motion-brief-dallas-post-event-follow-up');
  });

  it('never emits a UUID and fails loud when a brief has no usable name', () => {
    const key = 'motion_brief:3114d23e-5402-4836-a325-38b51138c39a';
    expect(subjectSlugForKey(key, '3114d23e-5402-4836-a325-38b51138c39a')).toBeNull();
    expect(subjectSlugForKey(key)).toBeNull();
    expect(subjectSlugForKey(key, '')).toBeNull();
    expect(subjectSlugForKey(key, 'Motion brief — ')).toBeNull();
  });

  it('keeps articles bare with the reserved-prefix escape and passes slugs through', () => {
    expect(subjectSlugForKey('article:acme-onboarding')).toBe('acme-onboarding');
    expect(subjectSlugForKey('displacement-field-notes')).toBe('displacement-field-notes');
    expect(subjectSlugForKey('article:motion-brief-x')).toBe('article-motion-brief-x');
    expect(subjectSlugForKey('entity-acme')).toBe('entity-acme');
    expect(subjectSlugForKey('concept-account-state')).toBe('concept-account-state');
  });
});

describe('subject slug map consumption (server-emitted pairs win)', () => {
  it('remembers and prefers the server pair over any derivation', () => {
    const map = new Map<string, string>();
    expect(resolveSubjectSlug(map, 'motion_brief:brief-1', 'motion-brief-q4-invite-brief')).toBe(
      'motion-brief-q4-invite-brief'
    );
    expect(map.get('motion_brief:brief-1')).toBe('motion-brief-q4-invite-brief');
    expect(resolveSubjectSlug(map, 'motion_brief:brief-1')).toBe('motion-brief-q4-invite-brief');
  });

  it('collects emitted pairs and derives only for unseen wire keys', () => {
    const map = new Map<string, string>();
    collectSubjectSlugs(map, [
      { subject_key: 'entity:account:acme', subject_slug: 'entity-acme' },
      { subject_key: 'claim_type:pricing' },
    ]);
    expect(resolveSubjectSlug(map, 'entity:account:acme')).toBe('entity-acme');
    expect(resolveSubjectSlug(map, 'claim_type:pricing')).toBe('concept-pricing');
    expect(map.get('entity:account:acme')).toBe('entity-acme');
  });
});

describe('articleSubjectKeyFromTitle reserved-prefix escape', () => {
  it('mints collision-free article keys for names that would shadow a kind namespace', () => {
    expect(articleSubjectKeyFromTitle('Displacement Field Notes')).toBe(
      'displacement-field-notes'
    );
    expect(articleSubjectKeyFromTitle('Entity foo')).toBe('article-entity-foo');
    expect(articleSubjectKeyFromTitle('Motion brief Dallas follow-up')).toBe(
      'article-motion-brief-dallas-follow-up'
    );
    expect(articleSubjectKeyFromTitle('A+B')).toBe('a-b');
    expect(articleSubjectKeyFromTitle('A B')).toBe('a-b');
    expect(articleSubjectKeyFromTitle('***')).toBe('untitled');
  });
});

describe('wiki error copy (X-3: never raw detail)', () => {
  it('translates save failures by status+context', () => {
    const unsupported = new ApiClientError('Method "PUT" not allowed.', 405, {
      detail: 'Method "PUT" not allowed.',
    });
    expect(wikiSaveErrorCopy(unsupported, 'fallback')).toBe(
      "This page can't be saved here yet — your draft is safe."
    );
    const csrf = new ApiClientError(
      'CSRF Failed: Origin checking failed - http://example.localhost:5192 does not match any trusted origins.',
      403,
      {
        detail:
          'CSRF Failed: Origin checking failed - http://example.localhost:5192 does not match any trusted origins.',
      }
    );
    expect(wikiSaveErrorCopy(csrf, 'fallback')).toBe(
      "Your changes didn't send — nothing was saved. Try again."
    );
    expect(wikiSaveErrorCopy(csrf, 'fallback')).not.toMatch(/session expired/i);
    const denied = new ApiClientError('Forbidden', 403, { detail: 'Forbidden' });
    expect(wikiSaveErrorCopy(denied, 'fallback')).toBe('You do not have permission for this.');
  });

  it('translates read failures and always joins two punctuated sentences', () => {
    const missing = new ApiClientError('wiki subject not found', 404, {
      detail: 'wiki subject not found',
    });
    const copy = wikiReadErrorCopy(missing, 'Your work was not changed.');
    expect(copy).toBe("We couldn't load that page just now. Your work was not changed.");
    expect(copy).not.toMatch(/subject/i);
    expect(joinSentences('No periods here', 'Second sentence')).toBe(
      'No periods here. Second sentence.'
    );
    expect(joinSentences('Already a sentence.', 'Second.')).toBe('Already a sentence. Second.');
  });
});
