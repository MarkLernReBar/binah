import { render } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import { WikiArticleBody } from '../wiki/WikiArticleBody';
import { BrainProposalBody } from './brainProposalBody';

const BODY = [
  '# What matters',
  '',
  'Mike is the CFO at [[PMI]] and works with **Kyle Woolaver**.',
  '',
  '- Owns the finance motion',
  '- Joined in 2019',
  '',
  '> Quoted from the call',
  '',
  'Uses `Yardi` daily.',
].join('\n');

describe('a proposed page body, rendered', () => {
  it('renders the reader’s blocks and marks instead of the stored markdown', () => {
    const { container } = render(<BrainProposalBody body={BODY} />);
    expect(container.querySelector('pre')).toBeNull();
    expect(container.querySelector('h5')?.textContent).toBe('What matters');
    expect(container.querySelector('strong')?.textContent).toBe('Kyle Woolaver');
    expect(container.querySelectorAll('li')).toHaveLength(2);
    expect(container.querySelector('blockquote')).not.toBeNull();
    expect(container.querySelector('code')?.textContent).toBe('Yardi');
    expect(container.textContent).not.toContain('[[');
    expect(container.textContent).not.toContain(']]');
    expect(container.textContent).not.toContain('**');
  });

  it('names a page reference instead of showing brackets or claiming it is broken', () => {
    const { container } = render(<BrainProposalBody body={BODY} />);
    const reference = container.querySelector('.brain-inline-reference');
    expect(reference?.textContent).toBe('PMI');
    expect(reference?.textContent).not.toContain('[');
    expect(container.querySelector('.wiki-unresolved-link')).toBeNull();
  });

  it('reads exactly as the reader reads the same body', () => {
    const reader = render(
      <WikiArticleBody body={BODY} links={[]} onOpenSubject={() => undefined} />
    );
    const card = render(<BrainProposalBody body={BODY} />);
    expect(card.container.textContent).toBe(reader.container.textContent);
  });

  it('says so when the page has no text yet', () => {
    const { container } = render(<BrainProposalBody body="" />);
    expect(container.textContent).toBe('This page has no text yet.');
    expect(container.querySelector('pre')).toBeNull();
  });
});
