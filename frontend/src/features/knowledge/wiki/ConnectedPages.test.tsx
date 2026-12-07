import { describe, expect, it } from 'vitest';
import { refusalLine } from './ConnectedPages';

describe('ConnectedPages refusal copy', () => {
  it('says what did not load and why, in plain words', () => {
    expect(refusalLine({ status: 403, detail: 'Page unavailable.' })).toBe(
      'Connected pages could not be loaded (error 403): Page unavailable.'
    );
  });

  it('still says what failed when the server gave no reason', () => {
    expect(refusalLine({ status: null, detail: '' })).toBe('Connected pages could not be loaded.');
  });
});
