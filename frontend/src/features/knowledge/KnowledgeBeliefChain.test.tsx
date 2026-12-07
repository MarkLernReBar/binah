/**
 * Belief chain and record drawer (visual parity V-09, V-10). Behaviour is proven
 * through the rendered chain; the rules jsdom cannot compute (kind colours, the
 * radius, the loop note) are pinned in `KnowledgeWorkspace.css`, so a revert to
 * the four-column card grid fails here instead of in a screenshot.
 */
import { render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, expect, it, vi } from 'vitest';

import { Drawer } from '@/design-system';
import type { KnowledgeClaim, KnowledgeOutcomeLineage } from '@/data/organizationKnowledge';
import { KnowledgeBeliefChain } from './KnowledgeBeliefChain';
import { RECORD_DRAWER_WIDTH } from './KnowledgeRecordDrawer';

// The chain renders bare, so the display-zone hook is mocked: no session query runs here.
const displayZone = vi.hoisted(() => ({ current: 'America/Los_Angeles' as string | undefined }));
vi.mock('@/lib/time/useDisplayTimeZone', () => ({
  useDisplayTimeZone: (fallback?: string) => displayZone.current ?? fallback,
}));

const AS_OF = '2026-08-30T12:00:00Z';
/** 05:00Z on Aug 31 is Aug 31 in New York (the runner zone) and Aug 30 in Los Angeles. */
const LATE_EVENING_LA = '2026-08-31T05:00:00Z';

/** A date as the chain shows it: the day, a year only off the current year, and the zone label. */
const shown = (prefix: string, day: string) =>
  new RegExp(`^${prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}${day}(, \\d{4})? PT$`);

function claim(overrides: Partial<KnowledgeClaim> = {}): KnowledgeClaim {
  return {
    claim_id: 'claim-safety',
    projection_id: 'projection-safety',
    object_type: 'company_research',
    subject_ref: 'fixture:claim:safety',
    text: 'Escalate an unresolved safety concern',
    authority: { key: 'fixture_authority', type: 'domain_module', version: 'v1' },
    epistemic_class: 'observed',
    context_dimensions: {},
    revision_number: 3,
    as_of: AS_OF,
    valid_until: null,
    contradiction_refs: [],
    history: [
      {
        revision_id: 'claim-safety',
        revision_number: 3,
        status: 'current',
        text: 'Escalate an unresolved safety concern',
        as_of: AS_OF,
        created_at: AS_OF,
      },
      {
        revision_id: 'claim-safety-v2',
        revision_number: 2,
        status: 'superseded',
        text: 'Escalate a safety concern after two days.',
        as_of: '2026-08-12T12:00:00Z',
        created_at: '2026-08-12T12:00:00Z',
      },
    ],
    evidence: [
      {
        evidence_id: 'evidence-call',
        source_type: 'interaction_record_evidence',
        source_ref: 'interaction-record:8f14e45f-ceea-467f-a1d6-1f',
        observed_at: AS_OF,
        locator: { timestamp: '12:41' },
      },
    ],
    payload: {
      evidence: { quote: 'We escalate the same day.', speaker: 'Operating lead' },
    },
    ...overrides,
  };
}

function lineage(id: string, overrides: Partial<KnowledgeOutcomeLineage> = {}) {
  return {
    relationship_id: id,
    outcome_claim: {
      claim_id: `outcome-${id}`,
      projection_id: `projection-${id}`,
      text: `The operating lead received escalation ${id}.`,
      occurred_at: AS_OF,
      authority: { key: 'fixture_authority', type: 'domain_module', version: 'v1' },
    },
    observation: {
      observation_id: `observation-${id}`,
      kind: 'outcome',
      occurred_at: AS_OF,
      observed_at: AS_OF,
      authoritative_source: { ledger: 'effect_ledger', outcome_ref: 'outcome-ref-internal' },
      execution: {
        type: 'workflow',
        label: 'Safety escalation',
        run_ref: 'run-ref-internal',
        step_ref: 'step-ref-internal',
      },
    },
    action: {
      label: `Escalation ${id} sent`,
      status: 'completed',
      effect: 'local_write',
      mode: 'live',
      receipt_ref: 'receipt-ref-internal',
    },
    context: { receipt_ref: 'context-receipt-internal' },
    evidence: [
      {
        evidence_id: `evidence-${id}`,
        source_type: 'aria_action_outcome_evidence',
        source_ref: 'aria-capability-outcome:internal',
        observed_at: AS_OF,
        excerpt: { speaker: 'Operating lead', text: 'I will take it today.' },
      },
    ],
    owner_action: { action_label: 'Open the escalation', href: '/command-center/escalations' },
    ...overrides,
  } satisfies KnowledgeOutcomeLineage;
}

const QUOTE = { quote: 'We escalate the same day.', speaker: 'Operating lead' };

function renderChain(options: {
  claim?: KnowledgeClaim;
  interaction?: typeof QUOTE | null;
  lineages?: KnowledgeOutcomeLineage[];
}) {
  return render(
    <KnowledgeBeliefChain
      claim={options.claim ?? claim()}
      interaction={options.interaction === undefined ? QUOTE : options.interaction}
      outcomeLineage={options.lineages ?? []}
    />
  );
}

const steps = () => within(screen.getByRole('list')).getAllByRole('listitem');
const kinds = () =>
  steps().map(step => step.querySelector('.knowledge-chain-kind')?.textContent ?? '');

describe('Belief chain steps (V-09)', () => {
  it('draws one numbered step per record, in order, each with its kind', () => {
    renderChain({ lineages: [lineage('a')] });
    expect(kinds()).toEqual(['Interaction', 'Fact', 'Action', 'Outcome']);
    expect(steps().map(step => step.querySelector('.knowledge-chain-number')?.textContent)).toEqual(
      ['1', '2', '3', '4']
    );
    expect(steps().map(step => step.className)).toEqual([
      'knowledge-chain-step is-evidence',
      'knowledge-chain-step is-fact',
      'knowledge-chain-step is-action',
      'knowledge-chain-step is-outcome',
    ]);
    expect(screen.getByText('Operating lead')).toBeVisible();
    expect(screen.getByText('“We escalate the same day.”')).toBeVisible();
    expect(screen.getByText(shown('Exact cited quote · ', 'Aug 30'))).toBeVisible();
    expect(screen.getByText('Escalation a sent')).toBeVisible();
    expect(screen.getByText(shown('Completed · Safety escalation · ', 'Aug 30'))).toBeVisible();
    expect(screen.getByText('The operating lead received escalation a.')).toBeVisible();
  });

  it('shows each step date as its calendar day in the viewer display zone', () => {
    const late = lineage('a');
    late.observation.occurred_at = LATE_EVENING_LA;
    late.outcome_claim.occurred_at = LATE_EVENING_LA;
    renderChain({ claim: claim({ as_of: LATE_EVENING_LA }), lineages: [late] });
    expect(screen.getByText(shown('Exact cited quote · ', 'Aug 30'))).toBeVisible();
    expect(screen.getByText(shown('Completed · Safety escalation · ', 'Aug 30'))).toBeVisible();
    expect(screen.getByText(shown('Completed · ', 'Aug 30'))).toBeVisible();
    expect(screen.queryByText(/Aug 31/)).toBeNull();
  });

  it('reads each action followed by the outcome it produced', () => {
    renderChain({ lineages: [lineage('a'), lineage('b')] });
    expect(kinds()).toEqual(['Interaction', 'Fact', 'Action', 'Outcome', 'Action', 'Outcome']);
    expect(steps()[3]).toHaveTextContent('escalation a');
    expect(steps()[5]).toHaveTextContent('escalation b');
  });

  it('keeps an absent action and outcome explicit and offers no record behind them', () => {
    renderChain({});
    expect(kinds()).toEqual(['Interaction', 'Fact', 'Action', 'Outcome']);
    expect(screen.getByText('No recorded action used this claim')).toBeVisible();
    expect(screen.getByText('No recorded outcome')).toBeVisible();
    expect(screen.getAllByRole('button', { name: /^Open record:/ })).toHaveLength(2);
    expect(within(steps()[2]!).queryByRole('button')).toBeNull();
    expect(within(steps()[3]!).queryByRole('button')).toBeNull();
  });

  it('shows each cited source as its own step when no quote was captured', () => {
    renderChain({
      interaction: null,
      claim: claim({
        payload: undefined,
        evidence: [
          {
            evidence_id: 'e1',
            source_type: 'integration_outcome_evidence',
            source_ref: 'integration-event:8f14e45f-ceea-467f-a1d6-1f:failed',
            observed_at: AS_OF,
            open_href: '/command-center/integrations',
            open_label: 'Open Integrations',
          },
          {
            evidence_id: 'e2',
            source_type: 'approved_document',
            source_ref: 'safety-policy-v2',
            observed_at: AS_OF,
          },
        ],
      }),
    });
    expect(kinds()).toEqual(['Interaction', 'Interaction', 'Fact', 'Action', 'Outcome']);
    expect(within(steps()[0]!).getByRole('button', { name: 'Open Integrations' })).toBeVisible();
    expect(screen.queryByText(/integration-event:/)).toBeNull();
  });

  it('gives every "Open record" button its own name, even when titles repeat', () => {
    const sameSource = (id: string) => ({
      evidence_id: id,
      source_type: 'approved_document',
      source_ref: `policy-${id}`,
      observed_at: AS_OF,
    });
    renderChain({
      interaction: null,
      claim: claim({ payload: undefined, evidence: [sameSource('e1'), sameSource('e2')] }),
      lineages: [
        lineage('a', { action: { ...lineage('a').action, label: 'Same action' } }),
        lineage('b', { action: { ...lineage('b').action, label: 'Same action' } }),
      ],
    });
    const names = screen
      .getAllByRole('button', { name: /^Open record:/ })
      .map(button => button.getAttribute('aria-label'));
    expect(names.length).toBeGreaterThanOrEqual(6);
    expect(new Set(names).size).toBe(names.length);
    expect(names.every(name => /^Open record: .+ \(step \d+\)$/.test(name ?? ''))).toBe(true);
  });

  it('closes the chain with the loop note', () => {
    renderChain({});
    expect(
      screen.getByText(/The outcome becomes evidence for the next version of this fact\./)
    ).toBeVisible();
  });
});

describe('Record drawer (V-10)', () => {
  const FACT = /^Open record: Escalate an unresolved safety concern/;

  async function openRecord(name: string | RegExp) {
    const user = userEvent.setup();
    const trigger = screen.getByRole('button', { name });
    await user.click(trigger);
    return { user, trigger, dialog: await screen.findByRole('dialog') };
  }

  it('opens the fact with every version once, 520px wide', async () => {
    renderChain({});
    const { dialog } = await openRecord(FACT);
    expect(dialog).toHaveAccessibleName('Fact record · versions');
    expect(dialog).toHaveStyle({ width: `${RECORD_DRAWER_WIDTH}px` });
    expect(RECORD_DRAWER_WIDTH).toBe(520);
    const versions = within(dialog).getAllByRole('listitem');
    expect(versions).toHaveLength(2);
    expect(versions[0]).toHaveTextContent(/Version 3 · Current · Aug 30(, \d{4})? PT/);
    expect(versions[1]).toHaveTextContent(/Version 2 · Superseded · Aug 12(, \d{4})? PT/);
    expect(versions[1]).toHaveTextContent('Escalate a safety concern after two days.');
    expect(within(dialog).getAllByText(/^Version 3 ·/)).toHaveLength(1);
    expect(
      within(dialog).getByText('Every version is kept. Nothing is overwritten.')
    ).toBeVisible();
  });

  it('adds the current version when the history leaves it out', async () => {
    const earlier = claim().history!.filter(version => version.status !== 'current');
    renderChain({ claim: claim({ history: earlier }) });
    const { dialog } = await openRecord(FACT);
    const versions = within(dialog).getAllByRole('listitem');
    expect(versions).toHaveLength(2);
    expect(versions[0]).toHaveTextContent(/Version 3 · Current · Aug 30(, \d{4})? PT/);
    expect(versions[1]).toHaveTextContent(/Version 2 · Superseded · Aug 12(, \d{4})? PT/);
  });

  it('says so when no earlier version exists', async () => {
    renderChain({ claim: claim({ history: undefined }) });
    const { dialog } = await openRecord(FACT);
    expect(within(dialog).getAllByRole('listitem')).toHaveLength(1);
    expect(within(dialog).getByText('No earlier version exists.')).toBeVisible();
  });

  it('opens the cited interaction with its time and place, in the workspace words', async () => {
    renderChain({});
    const { dialog } = await openRecord(/^Open record: Operating lead/);
    expect(dialog).toHaveAccessibleName('Interaction record · Operating lead');
    expect(within(dialog).getByText('“We escalate the same day.”')).toBeVisible();
    expect(within(dialog).getByText('When')).toBeVisible();
    expect(within(dialog).getByText(shown('', 'Aug 30'))).toBeVisible();
    expect(within(dialog).getByText('Timestamp · 12:41')).toBeVisible();
    expect(dialog).not.toHaveTextContent(/interaction-record:|Observed|Governed source/);
  });

  it('opens the cited interaction on its display-zone day', async () => {
    renderChain({ claim: claim({ as_of: LATE_EVENING_LA }) });
    const { dialog } = await openRecord(/^Open record: Operating lead/);
    expect(within(dialog).getByText(shown('', 'Aug 30'))).toBeVisible();
    expect(dialog).not.toHaveTextContent(/Aug 31/);
  });

  it('opens evidence from a source type with no label without the fallback wording', async () => {
    renderChain({
      interaction: null,
      claim: claim({
        payload: undefined,
        evidence: [
          {
            evidence_id: 'e1',
            source_type: 'meeting_transcript',
            source_ref: 'leadership-weekly-2026-08-29',
            observed_at: AS_OF,
          },
        ],
      }),
    });
    const { dialog } = await openRecord(/^Open record: .+ \(step 1\)$/);
    expect(dialog).toHaveAccessibleName('Evidence record');
    expect(within(dialog).getByText('When')).toBeVisible();
    expect(dialog).not.toHaveTextContent(/Governed source|Observed/);
  });

  it('opens the action and the outcome without exposing runtime references', async () => {
    renderChain({ lineages: [lineage('a')] });
    const leaks = /local_write|ref-internal|aria-capability-outcome|receipt/;

    const action = await openRecord(/^Open record: Escalation a sent/);
    expect(action.dialog).toHaveAccessibleName('Action record');
    expect(within(action.dialog).getByText('Completed')).toBeVisible();
    expect(within(action.dialog).getByText('Safety escalation')).toBeVisible();
    expect(action.dialog).not.toHaveTextContent(leaks);
    await action.user.click(within(action.dialog).getByRole('button', { name: 'Done' }));
    expect(screen.queryByRole('dialog')).toBeNull();

    const outcome = await openRecord(/^Open record: The operating lead received escalation a\./);
    expect(outcome.dialog).toHaveAccessibleName('Outcome record');
    expect(within(outcome.dialog).getByText('Recorded action outcome')).toBeVisible();
    expect(
      within(outcome.dialog).getByRole('button', { name: 'Open the escalation' })
    ).toBeVisible();
    expect(outcome.dialog).not.toHaveTextContent(leaks);
  });

  it('closes with Escape and the header close, and returns focus to the step link', async () => {
    renderChain({});
    const first = await openRecord(FACT);
    await first.user.keyboard('{Escape}');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(first.trigger).toHaveFocus();

    const second = await openRecord(FACT);
    await second.user.click(within(second.dialog).getByRole('button', { name: 'Close record' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(second.trigger).toHaveFocus();
  });

  it('closes an open record when the chain moves to another claim', async () => {
    const view = renderChain({});
    await openRecord(FACT);
    view.rerender(
      <KnowledgeBeliefChain
        claim={claim({ claim_id: 'claim-other', text: 'Another claim' })}
        interaction={QUOTE}
        outcomeLineage={[]}
      />
    );
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByText('Another claim')).toBeVisible();
  });

  it('does not change the shared Drawer defaults', async () => {
    render(<Drawer title="Default drawer" open onClose={() => undefined} />);
    expect(await screen.findByRole('dialog')).toHaveStyle({ width: '420px' });
  });
});

describe('Belief chain layout contract (KnowledgeWorkspace.css)', () => {
  const css = readFileSync(path.join(__dirname, 'KnowledgeWorkspace.css'), 'utf8');

  /** The declaration block of an exact selector, whitespace-normalized. */
  function rule(selector: string): string {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const match = css.match(new RegExp(`(?:^|\\n)${escaped}\\s*\\{([^}]*)\\}`));
    if (!match) throw new Error(`KnowledgeWorkspace.css has no rule for ${selector}`);
    return match[1].replace(/\s+/g, ' ').trim();
  }

  it('draws a bordered column with a 3px kind-coloured left rule (demo:1000-1010)', () => {
    expect(rule('.knowledge-chain-frame')).toContain('border: 1px solid var(--rb-border)');
    expect(rule('.knowledge-chain-frame')).toContain('border-radius: var(--rb-radius-lg)');
    expect(rule('.knowledge-chain-frame')).toContain('overflow: hidden');
    expect(rule('.knowledge-chain')).toContain('flex-direction: column');
    expect(rule('.knowledge-chain-step')).toContain('border-left: 3px solid var(--rb-border)');
    expect(rule('.knowledge-chain-number')).toContain('width: 20px');
    expect(rule('.knowledge-chain-number')).toContain('height: 20px');
  });

  it('colours the rule and label by kind: info, teal, ai, warning (demo:1008-1011)', () => {
    const expected: Array<[string, string, string]> = [
      ['evidence', '--rb-info', '--rb-info'],
      ['fact', '--rb-teal', '--rb-teal-text'],
      ['action', '--rb-ai', '--rb-ai'],
      ['outcome', '--rb-warning', '--rb-warning-text'],
    ];
    for (const [kind, rule_, label] of expected) {
      expect(rule(`.knowledge-chain-step.is-${kind}`)).toContain(
        `border-left-color: var(${rule_})`
      );
      expect(rule(`.knowledge-chain-step.is-${kind} .knowledge-chain-kind`)).toContain(
        `color: var(${label})`
      );
    }
  });

  it('draws "Open record" as a plain teal link and the drawer close as a bare icon (demo:1006, 480)', () => {
    for (const selector of ['.knowledge-chain-record-link', '.knowledge-record-close']) {
      expect(rule(selector)).toContain('background: transparent');
      expect(rule(selector)).toContain('border: 0');
      expect(rule(selector)).toContain('padding: 0');
    }
    expect(rule('.knowledge-chain-record-link')).toContain('color: var(--rb-teal-text)');
  });

  it('extends the link and the close button to touch size on coarse pointers', () => {
    const block = css.slice(
      css.indexOf('@media (pointer: coarse) {\n  .knowledge-chain-record-link')
    );
    expect(block).toContain('.knowledge-record-close');
    expect(block).toContain('min-block-size: calc(var(--rb-space-3xl) + var(--rb-space-2xs))');
    expect(block).toContain('min-inline-size: calc(var(--rb-space-3xl) + var(--rb-space-2xs))');
  });

  it('shades the loop note teal (demo:1011)', () => {
    expect(rule('.knowledge-chain-loop')).toContain('background: var(--rb-teal-soft)');
    expect(rule('.knowledge-chain-loop')).toContain('color: var(--rb-teal-text)');
  });

  it('is gone from the four-column grid and the card-per-record layout', () => {
    expect(css).not.toContain('.knowledge-chain-grid');
    expect(css).not.toContain('.knowledge-chain-card');
  });

  it('uses no value-named tokens in the chain or drawer rules', () => {
    const start = css.indexOf('/* Belief chain (demo:1000-1012)');
    const end = css.indexOf('.knowledge-chain-history {');
    const block = css.slice(start, end);
    expect(start).toBeGreaterThan(-1);
    expect(block).not.toMatch(/--rb-source-|--rb-alpha-/);
    expect(block).not.toMatch(/#[0-9a-f]{3,8}\b|rgba?\(/i);
  });
});
