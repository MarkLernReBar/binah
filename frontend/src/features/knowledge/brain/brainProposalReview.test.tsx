import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';

import {
  ProposalReview,
  proposedAtLabel,
  type PreviewState,
  type SelectedReview,
} from './brainProposalReview';
import type {
  BrainClaimSnapshot,
  BrainPageSnapshot,
  BrainPageType,
  BrainProposalPreview,
} from './brainContracts';

vi.mock('@/data/useSessionIdentity', () => ({
  useSessionIdentity: () => ({
    data: { userId: '17', timezone: null },
    isSuccess: true,
    isPending: false,
  }),
}));

const PAGE_ID = '11111111-1111-4111-8111-111111111111';
const CLAIM_ID = '22222222-2222-4222-8222-222222222222';
const BASE_CLAIM_ID = '55555555-5555-4555-8555-555555555555';
const EDIT_ID = '33333333-3333-4333-8333-333333333333';
const REVISION_ID = '44444444-4444-4444-8444-444444444444';
const TOKEN = `bp1:${'c'.repeat(64)}`;
const WHEN = '2026-11-07T23:04:59.693165+00:00';

const PROPOSED_TEXT = [
  '# Unknowns',
  '',
  'Mike is the CFO at [[PMI]] and works with **Kyle Woolaver**.',
  '',
  '- Owns the finance motion',
  '- Joined in 2019',
].join('\n');

const claim = (overrides: Partial<BrainClaimSnapshot> = {}): BrainClaimSnapshot => ({
  claim_id: CLAIM_ID,
  text: 'Mike is the CFO at Northwind.',
  source_ref: 'brain_page_unlinked:mike-cfo',
  observed_at: WHEN,
  confidence: 'high',
  ...overrides,
});

const newPagePreview = (overrides: Partial<BrainProposalPreview['proposed']> = {}) => {
  const snapshot: BrainPageSnapshot = {
    page_type: 'person',
    title: 'Mike',
    body: PROPOSED_TEXT,
    as_of: WHEN,
    claims: [claim(), claim({ claim_id: BASE_CLAIM_ID, text: 'Mike joined in 2019.' })],
    ...overrides,
  };
  return {
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: {
      kind: 'page',
      page_id: PAGE_ID,
      page_slug: 'mike-cfo',
      proposal_id: PAGE_ID,
      with_claims: true,
    },
    proposer: { actor_ref: 'brain-bundle:acme_financial:abc', kind: 'system', proposed_at: WHEN },
    reason: null,
    base: { kind: 'absent', version: 0, revision_id: null, content: null },
    proposed: snapshot,
    deferred_claims: [],
    diff: {
      title_changed: true,
      body_changed: true,
      title_unified: `- \n+ Mike`,
      body_unified: `- \n+ ${PROPOSED_TEXT}`,
      claims_added: [CLAIM_ID, BASE_CLAIM_ID],
      claims_removed: [],
    },
    preview_token: TOKEN,
  } satisfies BrainProposalPreview;
};

const editPreview = (): BrainProposalPreview => {
  const base: BrainPageSnapshot = {
    page_type: 'pricing',
    title: 'Pricing rules',
    body: 'Annual plans save 10%.',
    as_of: WHEN,
    claims: [],
  };
  return {
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: {
      kind: 'edit',
      page_id: PAGE_ID,
      page_slug: 'pricing',
      proposal_id: EDIT_ID,
      with_claims: null,
    },
    proposer: { actor_ref: 'user:12', kind: 'member', proposed_at: WHEN },
    reason: 'The old threshold is out of date.',
    base: { kind: 'revision', version: 4, revision_id: REVISION_ID, content: base },
    proposed: { ...base, title: 'Pricing policy', body: 'Annual plans save 15%.' },
    deferred_claims: [],
    diff: {
      title_changed: true,
      body_changed: true,
      title_unified: '- Pricing rules\n+ Pricing policy',
      body_unified: '- Annual plans save 10%.\n+ Annual plans save 15%.',
      claims_added: [],
      claims_removed: [],
    },
    preview_token: TOKEN,
  };
};

const claimPreview = (): BrainProposalPreview => {
  const base: BrainPageSnapshot = {
    page_type: 'pricing',
    title: 'Pricing rules',
    body: 'Annual plans save 10%.',
    as_of: WHEN,
    claims: [claim({ claim_id: BASE_CLAIM_ID, text: 'Annual plans save 10%.' })],
  };
  return {
    schema_version: 'brain-proposal-preview.v1',
    complete: true,
    target: {
      kind: 'claim',
      page_id: PAGE_ID,
      page_slug: 'pricing',
      proposal_id: CLAIM_ID,
      with_claims: null,
    },
    proposer: { actor_ref: null, kind: null, proposed_at: WHEN },
    reason: null,
    base: { kind: 'revision', version: 4, revision_id: REVISION_ID, content: base },
    proposed: { ...base, claims: [...base.claims, claim()] },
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
};

const item = (overrides: Partial<SelectedReview> = {}): SelectedReview => ({
  key: `page:${PAGE_ID}`,
  title: 'Mike',
  typeKey: 'person',
  kindLine: '',
  summary: '',
  origin: { kind: 'system', ref: 'brain-bundle:acme_financial:abc' },
  selection: { kind: 'page', page_id: PAGE_ID, with_claims: true },
  generation: 1,
  scopeKey: 'scope',
  ...overrides,
});

function renderCard(overrides: Partial<ComponentProps<typeof ProposalReview>> = {}) {
  const props: ComponentProps<typeof ProposalReview> = {
    item: item(),
    state: { kind: 'ready', preview: newPagePreview() } as PreviewState,
    headingRef: () => undefined,
    canManage: true,
    busy: false,
    ownsDismiss: true,
    failure: null,
    dismissing: false,
    reason: '',
    onReasonChange: () => undefined,
    onStartDismiss: () => undefined,
    onDismiss: () => undefined,
    onCancelDismiss: () => undefined,
    onReload: () => undefined,
    onClose: () => undefined,
    onAccept: () => undefined,
    onRecoverUnknown: () => undefined,
    ...overrides,
  };
  return render(<ProposalReview {...props} />);
}

/** Everything a reader sees, with the closed administrator details taken out of the count. */
function readerText(container: HTMLElement): string {
  const clone = container.cloneNode(true) as HTMLElement;
  clone.querySelectorAll('details').forEach(node => node.remove());
  return clone.textContent ?? '';
}

describe('a page proposal a person can decide on', () => {
  it('[acceptance] says what accepting does, what the page is, and what it says', () => {
    const { container } = renderCard();
    expect(screen.getByRole('heading', { name: 'Review: Mike' })).toBeInTheDocument();
    expect(
      screen.getByText(
        'Accepting publishes this page in your Company Brain. Readers can find it, and Binah can cite it in answers.'
      )
    ).toBeVisible();
    expect(screen.getByText('Person')).toBeVisible();
    expect(screen.getByRole('region', { name: 'What it says' })).toBeVisible();
    expect(container.querySelector('.brain-review-what pre')).toBeNull();
    expect(readerText(container)).not.toContain('[[PMI]]');
    expect(readerText(container)).not.toContain('**');
    // Read as one sentence, even though the marks live inside it.
    expect(container.querySelector('.brain-review-what')?.textContent).toContain(
      'Mike is the CFO at PMI and works with Kyle Woolaver.'
    );
    expect(screen.getByText('Kyle Woolaver')).toBeVisible();
    expect(screen.getByText('Facts included (2)')).toBeVisible();
    expect(screen.getAllByText(/Source: automatic check/)).toHaveLength(2);
    expect(screen.getByRole('region', { name: 'Where it came from' })).toBeVisible();
  });

  it('[acceptance] keeps the audit record, but closed inside the administrator details', () => {
    const { container } = renderCard();
    const details = container.querySelector('details');
    expect(details).not.toBeNull();
    expect(details!.open).toBe(false);
    expect(screen.getByText('Administrator details')).toBeVisible();
    // The technical record is still there, for the person who needs it - and only there.
    expect(details!.textContent).toContain('mike-cfo');
    expect(details!.textContent).toContain(WHEN);
    expect(details!.textContent).not.toContain('no previous revision');
    // A new page has nothing to compare with, so no diff is fabricated for it.
    expect(details!.textContent).toContain('No earlier version to compare.');
    expect(details!.querySelector('pre')).toBeNull();
    expect(container.querySelectorAll('pre')).toHaveLength(0);
    expect(container.querySelectorAll('ins, del')).toHaveLength(0);
  });

  it('[acceptance] drops the auditor’s vocabulary from everything a reader sees', () => {
    const { container } = renderCard();
    const text = readerText(container);
    expect(text).not.toContain('no previous revision');
    expect(text).not.toContain('No reason was recorded.');
    expect(text).not.toContain(WHEN);
    expect(text).not.toContain('2026-11-07');
    expect(text).not.toMatch(/\bslug\b/i);
    expect(text).not.toMatch(/\brevision\b/i);
    expect(text).not.toMatch(/\bbusiness metadata\b/i);
    expect(text).not.toMatch(/\bunified diff\b/i);
    expect(text).not.toContain('Source reference');
    expect(screen.queryByText('Proposed page')).toBeNull();
    expect(screen.queryByText('Accepted version')).toBeNull();
    expect(screen.queryByText('Changes')).toBeNull();
  });

  it('shows the recorded reason only when one was recorded', () => {
    renderCard();
    expect(screen.queryByText(/Why it was suggested/)).toBeNull();
    renderCard({
      state: {
        kind: 'ready',
        preview: { ...newPagePreview(), reason: 'The nightly check found a new person page.' },
      },
    });
    expect(
      screen.getAllByText('Why it was suggested: The nightly check found a new person page.')
    ).toHaveLength(1);
  });

  it('names the client a Brain migration came from, and a teammate by their ref', () => {
    const first = renderCard();
    expect(first.getByText('Imported with the Acme Financial Brain migration')).toBeVisible();
    first.unmount();
    renderCard({
      item: item({
        key: `edit:${EDIT_ID}`,
        title: 'Pricing policy',
        typeKey: null,
        origin: { ref: 'user:12' },
      }),
      state: { kind: 'ready', preview: editPreview() },
    });
    expect(screen.getByText('Suggested by a teammate')).toBeVisible();
  });

  it('shows a time a person reads, never the wire timestamp', () => {
    const { container } = renderCard();
    expect(readerText(container)).toContain(proposedAtLabel(WHEN));
  });

  it('pins the decision bar to the pane and keeps both decisions reachable', () => {
    renderCard();
    expect(screen.getByRole('button', { name: 'Dismiss' })).toBeVisible();
    expect(screen.getByRole('button', { name: 'Accept page' })).toBeVisible();
    expect(screen.getByText('Dismiss keeps it out of the Brain.')).toBeVisible();
  });

  it('says so when the page has no text yet, and never claims a fact it does not have', () => {
    renderCard({
      state: {
        kind: 'ready',
        preview: newPagePreview({ body: '', claims: [] }),
      },
    });
    expect(screen.getByText('This page has no text yet.')).toBeVisible();
    expect(screen.queryByRole('region', { name: 'Facts included' })).toBeNull();
    renderCard({
      state: {
        kind: 'ready',
        preview: newPagePreview({ body: 'Readable text only.', claims: [] }),
      },
    });
    expect(
      screen.getAllByText('This page has no cited facts; it is readable text only.')
    ).toHaveLength(1);
  });
});

describe('a page edit a person can decide on', () => {
  it('[acceptance] leads with what changed and marks the words that moved', () => {
    const { container } = renderCard({
      item: item({ key: `edit:${EDIT_ID}`, title: 'Pricing policy', typeKey: null }),
      state: { kind: 'ready', preview: editPreview() },
    });
    expect(screen.getByRole('region', { name: 'What changed' })).toBeVisible();
    expect(
      screen.getByText('The title changes from “Pricing rules” to “Pricing policy”.')
    ).toBeVisible();
    expect(
      screen.getByText('Accepting replaces the current version of this page with this one.')
    ).toBeVisible();
    expect(container.querySelector('ins')?.textContent).toContain('15%');
    expect(container.querySelector('del')?.textContent).toContain('10%');
    expect(screen.queryByRole('region', { name: 'What it says' })).toBeNull();
    const details = container.querySelector('details')!;
    expect(details.open).toBe(false);
    expect(details.textContent).toContain('- Annual plans save 10%.');
    expect(details.textContent).toContain('Lines beginning with − were removed.');
    expect(screen.getByRole('button', { name: 'Accept change' })).toBeVisible();
  });

  it('keeps the reason in one place, so an edit does not say it twice', () => {
    renderCard({
      item: item({ key: `edit:${EDIT_ID}`, title: 'Pricing policy', typeKey: null }),
      state: { kind: 'ready', preview: editPreview() },
    });
    expect(screen.getAllByText(/The old threshold is out of date\./)).toHaveLength(1);
  });
});

describe('a fact proposal a person can decide on', () => {
  it('[acceptance] says which page the fact joins, and where the fact came from', () => {
    const { container } = renderCard({
      item: item({
        key: `claim:${CLAIM_ID}`,
        title: 'Mike is the CFO at Northwind.',
        typeKey: null,
        kindLine: 'New fact',
        origin: null,
      }),
      state: { kind: 'ready', preview: claimPreview() },
    });
    expect(screen.getByText('Accepting adds this fact to Pricing rules.')).toBeVisible();
    expect(screen.getByRole('button', { name: 'Accept fact' })).toBeVisible();
    expect(screen.getByText('Source: automatic check')).toBeVisible();
    expect(container.querySelector('details')!.textContent).toContain('Version 4');
    expect(screen.queryByRole('region', { name: 'Facts included' })).toBeNull();
  });
});

describe('one reason form, wherever it is mounted', () => {
  it('renders no form here when the row owns Dismiss, and the form when the card does', () => {
    const rowOwned = renderCard({ ownsDismiss: false, dismissing: true });
    expect(rowOwned.queryByLabelText('Why are you dismissing this?')).toBeNull();
    expect(rowOwned.queryByRole('button', { name: 'Dismiss with this reason' })).toBeNull();
    rowOwned.unmount();
    const cardOwned = renderCard({ ownsDismiss: true, dismissing: true });
    expect(cardOwned.getByLabelText('Why are you dismissing this?')).toBeVisible();
    expect(cardOwned.getByRole('button', { name: 'Dismiss with this reason' })).toBeVisible();
    // The decision bar steps aside while the reason is being written.
    expect(cardOwned.queryByRole('button', { name: 'Accept page' })).toBeNull();
  });

  it('shows exactly one Dismiss even when the preview has not loaded and the row is off screen', () => {
    // The detached, preview-less state: the card owns the control, and the reason form replaces it.
    const closed = renderCard({
      ownsDismiss: true,
      dismissing: false,
      state: { kind: 'load_failed', failure: { kind: 'failed', message: 'Not loaded.' } },
    });
    expect(closed.getAllByRole('button', { name: 'Dismiss' })).toHaveLength(1);
    closed.unmount();
    const open = renderCard({
      ownsDismiss: true,
      dismissing: true,
      state: { kind: 'load_failed', failure: { kind: 'failed', message: 'Not loaded.' } },
    });
    expect(open.queryByRole('button', { name: 'Dismiss' })).toBeNull();
    expect(open.getByRole('button', { name: 'Dismiss with this reason' })).toBeVisible();
  });

  it('keeps the form usable: its own lock is the queue’s, not the fact that it is open', () => {
    renderCard({ ownsDismiss: true, dismissing: true, busy: false, reason: 'Not supported' });
    expect(screen.getByRole('button', { name: 'Dismiss with this reason' })).toBeEnabled();
    expect(screen.getByRole('button', { name: 'Keep it in the queue' })).toBeEnabled();
  });
});

describe('a dismiss that fails is never silent', () => {
  it('shows the failure once, in the card that owns the decision', () => {
    renderCard({
      busy: false,
      failure: { kind: 'failed', message: 'The reason could not be saved.' },
    });
    expect(screen.getAllByText('The reason could not be saved.')).toHaveLength(1);
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });
});

describe('every filing group reaches the screen with its own chip', () => {
  const groups: Array<[BrainPageType, string, string]> = [
    ['company-description', 'Company Description', 'Company'],
    ['icp', 'ICP', 'Market'],
    ['positioning', 'Positioning', 'Story'],
    ['talk-track', 'Talk Track', 'Motion'],
    ['decision', 'Decision', 'Memory'],
    ['guardrail', 'Guardrail', 'Support'],
  ];

  it.each(groups)('files %s under %s', (pageType, label, group) => {
    renderCard({
      item: item({ title: `${label} page`, typeKey: pageType }),
      state: { kind: 'ready', preview: newPagePreview({ page_type: pageType }) },
    });
    expect(screen.getByText(label)).toBeVisible();
    expect(screen.getByText(group)).toBeVisible();
  });

  it('shows no group chip for a type that has no filing group', () => {
    renderCard();
    expect(screen.getByText('Person')).toBeVisible();
    expect(screen.queryByText('People')).toBeNull();
  });
});
