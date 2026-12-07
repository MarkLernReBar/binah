import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { expect, it, vi } from 'vitest';
import { WikiArticleEditor } from './WikiArticleEditor';

function renderCreate(onSave = vi.fn()) {
  render(
    <WikiArticleEditor
      mode="create"
      title=""
      body=""
      pending={false}
      error={null}
      onSave={onSave}
      onCancel={() => undefined}
    />
  );
  return onSave;
}

it('asks what is being added and files the new page under the chosen category', async () => {
  const user = userEvent.setup();
  const onSave = renderCreate();
  expect(screen.getByText('What are you adding?')).toBeInTheDocument();
  expect(screen.getByTestId('wiki-lives-in')).toHaveTextContent(
    'This is a proposal. An administrator reviews it'
  );

  await user.click(screen.getByRole('button', { name: /Messaging and voice/ }));
  await user.type(screen.getByLabelText('Page title'), 'Warm and direct');
  expect(screen.getByTestId('wiki-lives-in')).toHaveTextContent(
    'This is a proposal until an administrator accepts it. Then it will live in Messaging and voice › Warm and direct'
  );
  await user.type(screen.getByLabelText('Page body'), 'No filler.');
  await user.click(screen.getByRole('button', { name: 'Send for review' }));

  expect(onSave).toHaveBeenCalledWith({
    title: 'Warm and direct',
    body: 'No filler.\n\nFiled under [[Messaging and voice]]',
    scope: 'shared',
    category: 'Messaging and voice',
  });
});

it('saves an unfiled page unchanged and does not show the picker when editing', async () => {
  const user = userEvent.setup();
  const onSave = renderCreate();
  await user.type(screen.getByLabelText('Page title'), 'Loose note');
  await user.type(screen.getByLabelText('Page body'), 'Body.');
  await user.click(screen.getByRole('button', { name: 'Send for review' }));
  expect(onSave).toHaveBeenCalledWith({
    title: 'Loose note',
    body: 'Body.',
    scope: 'shared',
    category: '',
  });
});

it('sends scope personal when Only me is chosen and says it stays private', async () => {
  const user = userEvent.setup();
  const onSave = renderCreate();
  await user.click(screen.getByRole('button', { name: /Only me/ }));
  expect(screen.getByTestId('wiki-lives-in')).toHaveTextContent('will not appear in the shared Brain');
  await user.type(screen.getByLabelText('Page title'), 'My note');
  await user.type(screen.getByLabelText('Page body'), 'Private.');
  await user.click(screen.getByRole('button', { name: 'Save privately' }));
  expect(onSave).toHaveBeenCalledWith({
    title: 'My note',
    body: 'Private.',
    scope: 'personal',
    category: '',
  });
});

it('says that an edit publishes immediately, and that only administrators edit', () => {
  render(
    <WikiArticleEditor
      mode="edit"
      title="Acme"
      body="Body."
      pending={false}
      error={null}
      onSave={() => undefined}
      onCancel={() => undefined}
    />
  );
  expect(screen.getByTestId('wiki-edit-rule')).toHaveTextContent('publish immediately');
  expect(screen.queryByTestId('wiki-scope-picker')).toBeNull();
});
