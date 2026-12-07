/**
 * The screen's behaviour, proven through the rendered page and the requests it makes.
 *
 * The assertions are about what an operator can do and see, not about internal state:
 * the citation is a real link with the server's path, the empty answer is visible and
 * announced, a spent allowance says how many searches are left, the follow-up posts
 * the page id (never a new question), and a proposal is rendered as waiting — never
 * as a citation.
 */
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';

import { testMswServer } from '@/tests/setup';
import BinahAssistantScreen from './index';

const SCOPE = {
  reader: { actor_id: 'user-1', access_grants_count: 0 },
  finder: { admitted: false, reason: 'not searched: profile lens unavailable' },
  mounts: {
    tools: {
      knowledge_search: { tool: 'knowledge_search', admitted: true, reason: 'mounted' },
    },
    admitted: ['knowledge_search'],
  },
  limits: {
    max_question_chars: 200,
    searches_per_conversation: 4,
    proposals_per_conversation: 3,
    citations_per_query: 5,
    followup_pages: 3,
    max_previous_answer_chars: 20000,
  },
  routes: { knowledge_page: '/knowledge?page=<page_id>', review_queue: '/knowledge?view=brain' },
};

const PAGE_ID = '0f4c1a3e-1d1e-4f4a-9c1a-6c1f4d2b7a10';

const CITATION = {
  ref: `brain:${PAGE_ID}`,
  page_id: PAGE_ID,
  slug: 'icp',
  title: 'ICP',
  page_type: 'icp',
  path: `/knowledge?page=${PAGE_ID}`,
  snippet: 'Mid-market property managers with 200 to 2000 units.',
  as_of: '2026-11-01T00:00:00+00:00',
  stale: false,
  owner: 'Ada Lovelace',
  claim_ids: ['claim-1'],
  source_refs: ['crm:account:42'],
  citation: `[accepted: ICP](/knowledge?page=${PAGE_ID})`,
  authority: 'accepted' as const,
};

function receipt(overrides: Record<string, unknown> = {}) {
  return {
    receipt_id: '00000000-0000-4000-8000-000000000001',
    kind: 'answer',
    operation: 'search_accepted_pages',
    status: 'succeeded',
    conversation_id: 'conv-1',
    actor_id: 'user-1',
    purpose: 'assistant_knowledge_query',
    question_hash: 'abc',
    served_page_ids: [PAGE_ID],
    citations: [CITATION],
    knowledge_receipt_id: null,
    budget: { search: { limit: 4, used: 1, remaining: 3 } },
    consumption: { citations: 1, claims: 1, scan_bounded: false },
    proves: ['every cited page was read through the accepted-page door for this reader'],
    does_not_prove: ['matching is by the page’s words, stems and close misspellings, not by meaning'],
    detail: {},
    latency_ms: 12,
    object_count: 1,
    created_at: '2026-11-01T00:00:00+00:00',
    ...overrides,
  };
}

function answer(overrides: Record<string, unknown> = {}) {
  return {
    status: 'grounded',
    citations: [CITATION],
    citation_lines: [CITATION.citation],
    empty_content: '',
    scan_bounded: false,
    lens_refusal: 'not searched: profile lens unavailable',
    latency_ms: 12,
    allowance: { limit: 4, used: 1, remaining: 3 },
    proves: ['every cited page was read through the accepted-page door for this reader'],
    does_not_prove: ['matching is by the page’s words, stems and close misspellings, not by meaning'],
    ...overrides,
  };
}

function serve({ query, followUpBody, proposal }: { query?: () => Response; followUpBody?: () => Response; proposal?: () => Response } = {}) {
  testMswServer.use(
    http.get('*/api/assistant/scope/', () => HttpResponse.json(SCOPE)),
    http.get('*/api/assistant/receipts/*', () => HttpResponse.json({ receipts: [receipt()], count: 1 })),
    http.post('*/api/assistant/query/', () =>
      query ? query() : HttpResponse.json({ answer: answer(), receipt: receipt() })
    ),
    http.post('*/api/assistant/follow-up/', () =>
      followUpBody
        ? followUpBody()
        : HttpResponse.json({
            status: 'succeeded',
            followup: '',
            reply: '',
            citations: [CITATION],
            pages: [{ id: PAGE_ID, slug: 'icp', title: 'ICP', page_type: 'icp', body: 'The page body.' }],
            receipt: receipt({ kind: 'followup', status: 'succeeded' }),
          })
    ),
    http.post('*/api/assistant/proposals/', () =>
      proposal
        ? proposal()
        : HttpResponse.json(
            {
              proposal: {
                status: 'proposed',
                activates_knowledge: false,
                page_id: '11111111-1111-4111-8111-111111111111',
                slug: 'renewal-discount',
                page_type: 'messaging',
                title: 'Renewal discount rule',
                review_url: '/knowledge?view=brain',
                next_step: 'Queued in Company Brain > Review for administrator acceptance.',
              },
              receipt: receipt({ kind: 'proposal', status: 'succeeded' }),
            },
            { status: 201 }
          )
    )
  );
}

describe('assistant Knowledge screen', () => {
  it('shows the source bound to the claim being quoted', async () => {
    const fact = { id: 'claim-1', text: 'Annual uplift 2.75%.', source_ref: 'signed:correction' };
    const current = { ...CITATION, evidence_kind: 'claim', snippet: fact.text, facts: [fact], source_refs: [fact.source_ref] };
    serve({ query: () => HttpResponse.json({ answer: answer({ citations: [current] }), receipt: receipt() }) });
    const user = userEvent.setup(); render(<BinahAssistantScreen />);
    await user.type(await screen.findByLabelText(/^question$/i), 'annual uplift');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));
    const card = await screen.findByTestId('ba-citation');
    await user.click(within(card).getByText('Source evidence (1)'));
    expect(within(card).getByText('signed:correction')).toBeInTheDocument();
  });

  it('keeps a document discoverable without rendering a retired source snippet', async () => {
    const doc = { ...CITATION, snippet: 'Annual uplift 4.25%', evidence_kind: 'document', claim_ids: [], source_refs: [] };
    serve({ query: () => HttpResponse.json({ answer: answer({ status: 'entry_points', citations: [doc], citation_lines: [] }), receipt: receipt() }) });
    const user = userEvent.setup(); render(<BinahAssistantScreen />);
    await user.type(await screen.findByLabelText(/^question$/i), 'annual uplift');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));
    const card = await screen.findByTestId('ba-citation');
    expect(within(card).getByRole('link', { name: 'ICP' })).toBeInTheDocument();
    expect(within(card).getByText('Document')).toBeInTheDocument();
    expect(within(card).queryByText(/4\.25%/)).not.toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('No current sourced claims');
  });

  it('shows the conversation limits and the native-page profile restriction', async () => {
    serve();
    render(<BinahAssistantScreen />);

    expect(await screen.findByRole('heading', { name: /ask the company brain/i })).toBeInTheDocument();
    const limits = await screen.findByLabelText('Conversation limits');
    expect(within(limits).getByText('4')).toBeInTheDocument();
    expect(within(limits).getByText('5')).toBeInTheDocument();
    expect(screen.getByText(/excludes native Brain pages/i)).toBeInTheDocument();
  });

  it('opens related catalog pages and labels an unjudged result', async () => {
    serve();
    testMswServer.use(http.post('*/api/assistant/finder/', () => HttpResponse.json({
      finder: { status: 'entry_points', judge: { status: 'unjudged', skip_reason: 'unconfigured' },
        recall: { complete: true, stopped: '' }, native_pages: '', allowance: null,
        entries: [{ subject_key: 'article:renewal', kind: 'article', title: 'Renewal guide',
          reader_path: '/knowledge?page=article%3Arenewal', why_snippet: 'Renewal policy',
          epistemic_status: 'observed', citation: null }] }, receipt: receipt({ kind: 'finder' }),
    })));
    render(<BinahAssistantScreen />);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText(/^question$/i), 'Renewal policy');
    await user.click(screen.getByRole('button', { name: 'Find related pages' }));
    expect(await screen.findByRole('link', { name: 'Renewal guide' })).toHaveAttribute(
      'href', '/knowledge?page=article%3Arenewal'
    );
    expect(screen.getByText(/Catalog order · unconfigured/)).toBeInTheDocument();
  });

  it('renders an accepted citation as a link with the server path', async () => {
    serve();
    const user = userEvent.setup();
    render(<BinahAssistantScreen />);

    await user.type(await screen.findByLabelText(/^question$/i), 'property managers');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));

    const citation = await screen.findByTestId('ba-citation');
    const link = within(citation).getByRole('link', { name: 'ICP' });
    expect(link).toHaveAttribute('href', `/knowledge?page=${PAGE_ID}`);
    expect(within(citation).getByText('Accepted')).toBeInTheDocument();
    expect(within(citation).getByText(`[accepted: ICP](/knowledge?page=${PAGE_ID})`)).toBeInTheDocument();
    expect(screen.getByRole('status')).toHaveTextContent('1 accepted page cited');
  });

  it('shows an empty answer instead of hiding it', async () => {
    serve({
      query: () =>
        HttpResponse.json({
          answer: answer({
            status: 'empty',
            citations: [],
            citation_lines: [],
            empty_content: 'Not recorded in the Company Brain.',
          }),
          receipt: receipt({ status: 'empty', served_page_ids: [], citations: [] }),
        }),
    });
    const user = userEvent.setup();
    render(<BinahAssistantScreen />);

    await user.type(await screen.findByLabelText(/^question$/i), 'our office dog');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));

    expect(await screen.findByTestId('ba-empty')).toHaveTextContent('Not recorded in the Company Brain.');
    expect(screen.getByRole('status')).toHaveTextContent('Nothing recorded');
  });

  it('says how many searches are left when the allowance is spent', async () => {
    serve({
      query: () =>
        HttpResponse.json(
          {
            error: {
              code: 'search_budget_exhausted',
              message: 'This conversation has used all 4 Knowledge searches.',
            },
            allowance: { limit: 4, used: 4, remaining: 0 },
          },
          { status: 429 }
        ),
    });
    const user = userEvent.setup();
    render(<BinahAssistantScreen />);

    await user.type(await screen.findByLabelText(/^question$/i), 'property managers');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));

    const refusal = await screen.findByTestId('ba-refusal');
    expect(refusal).toHaveTextContent('used all 4 Knowledge searches');
    expect(refusal).toHaveTextContent('0 of 4 searches left');
  });

  it('reads the cited page again by id', async () => {
    serve();
    const user = userEvent.setup();
    let posted: unknown = null;
    testMswServer.use(
      http.post('*/api/assistant/follow-up/', async ({ request }) => {
        posted = await request.json();
        return HttpResponse.json({
          status: 'succeeded',
          followup: '',
          reply: '',
          citations: [CITATION],
          pages: [{ id: PAGE_ID, slug: 'icp', title: 'ICP', page_type: 'icp', body: 'The page body.' }],
          receipt: receipt({ kind: 'followup' }),
        });
      })
    );
    render(<BinahAssistantScreen />);

    await user.type(await screen.findByLabelText(/^question$/i), 'property managers');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));
    await user.click(await screen.findByRole('button', { name: /read this page again/i }));

    expect(await screen.findByText('The page body.')).toBeInTheDocument();
    expect(posted).toMatchObject({ page_id: PAGE_ID });
    expect(posted).not.toHaveProperty('question');
  });

  it('renders a proposal as waiting for review, never as a citation', async () => {
    serve();
    const user = userEvent.setup();
    render(<BinahAssistantScreen />);

    await user.type(await screen.findByLabelText(/^title$/i), 'Renewal discount rule');
    await user.type(
      await screen.findByLabelText(/^statement$/i),
      'Renewals above twenty thousand get a five percent discount.'
    );
    await user.click(screen.getByRole('button', { name: /submit for review/i }));

    const proposed = await screen.findByTestId('ba-proposed');
    expect(proposed).toHaveTextContent('Nothing is active until a person accepts it.');
    expect(within(proposed).getByRole('link', { name: /open the review queue/i })).toHaveAttribute(
      'href',
      '/knowledge?view=brain'
    );
    expect(screen.queryByTestId('ba-citation')).not.toBeInTheDocument();
  });

  it('offers the follow-up form only where an answer cited a page', async () => {
    serve({
      query: () =>
        HttpResponse.json({
          answer: answer({ status: 'empty', citations: [], citation_lines: [], empty_content: 'Not recorded.' }),
          receipt: receipt({ status: 'empty' }),
        }),
    });
    const user = userEvent.setup();
    render(<BinahAssistantScreen />);

    await user.type(await screen.findByLabelText(/^question$/i), 'our office dog');
    await user.click(screen.getByRole('button', { name: /search the brain/i }));

    await screen.findByTestId('ba-empty');
    await waitFor(() =>
      expect(screen.queryByRole('form', { name: /ask about the answer above/i })).not.toBeInTheDocument()
    );
  });
});
