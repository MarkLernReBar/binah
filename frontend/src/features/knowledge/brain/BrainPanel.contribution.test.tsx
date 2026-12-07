import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { expect, it } from 'vitest';
import { SESSION_QUERY_KEY } from '@/data/useSession';
import { http, HttpResponse } from 'msw';
import { TEST_SESSION, testMswServer } from '@/tests/setup';
import { BrainPanel } from './BrainPanel';

function renderAs(role: 'user' | 'viewer') {
  const client = new QueryClient();
  client.setQueryData(SESSION_QUERY_KEY, { ...TEST_SESSION, role });
  return render(<QueryClientProvider client={client}><MemoryRouter>
    <BrainPanel canManage={false} />
  </MemoryRouter></QueryClientProvider>);
}

it('opens the proposal composer for a contributor', async () => {
  renderAs('user');
  await userEvent.click(screen.getByRole('button', { name: 'Add knowledge' }));
  expect(screen.getByRole('textbox', { name: 'Text to add' })).toBeInTheDocument();
});

it('keeps the proposal action out of a viewer’s workspace', () => {
  renderAs('viewer');
  expect(screen.queryByRole('button', { name: 'Add knowledge' })).toBeNull();
});


it('shows the filing judge separately from the statement extractor', async () => {
  const statement = 'Send refund requests to the billing team.';
  testMswServer.use(http.post('*/api/v1/organization-knowledge/brain/knowledge/prepare/', () =>
    HttpResponse.json({
      source: { kind: 'paste', text: statement, source_ref: 'fixture:refund', observed_on: '2026-01-01',
        title_hint: '', original_chars: statement.length, truncated: false, notes: [] },
      suggestion: { category: 'playbooks', category_label: 'Playbooks', folder: 'playbooks',
        title: 'Refund requests', statement, scope: 'shared', scope_reason: 'Operating procedure.',
        ambiguous: false, confidence: 'high', reason: 'Jev suggested Playbooks.', engine: 'keywords',
        fallback_reason: '', replaces: [], statement_source: 'source_sentence',
        category_decision: { status: 'suggested', choice: 'playbooks', probability: 0.96,
          model: 'fixture-judge', skip_reason: '' } },
      placement: { category: 'playbooks', folder: 'playbooks', page_type: 'play', label: 'Playbooks' },
      related: [], owner: { ref: 'user:7', name: 'Test Operator' },
    })
  ));
  renderAs('user');
  await userEvent.click(screen.getByRole('button', { name: 'Add knowledge' }));
  await userEvent.type(screen.getByRole('textbox', { name: 'Text to add' }), statement);
  await userEvent.click(screen.getByRole('button', { name: 'Let Binah sort it' }));
  expect(await screen.findByText('Category suggested by Jev')).toBeInTheDocument();
  expect(screen.getByRole('textbox', { name: 'Knowledge statement' })).toHaveValue(statement);
  expect(screen.getByText('Binah selected a sentence using text rules.')).toBeInTheDocument();
});
