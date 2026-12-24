import { expect, it } from 'vitest';
import { ApiError, errorText, UserError } from '../../src/core/errors';
import { hasTokenRun, redact } from '../../src/core/redact';
import { makeToken } from '../fakes';

it('removes tokens, bearer values and token-shaped runs', () => {
  const token = makeToken('z');
  expect(redact(`x ${token} y`)).toBe('x [redacted] y');
  expect(redact('Bearer short')).toBe('Bearer [redacted]');
  expect(redact('pin 1234 end', '1234')).toBe('pin [redacted] end');
  expect(hasTokenRun(token)).toBe(true); expect(hasTokenRun('plain text')).toBe(false);
});
it('keeps tokens out of every form of an error', () => {
  const token = makeToken('q');
  for (const error of [new ApiError('network', `failed ${token}`, { token }), new UserError(`failed ${token}`)]) {
    expect(`${error.message} ${String(error)} ${JSON.stringify(error)} ${error.stack}`).not.toContain(token);
  }
  expect(errorText(new Error('secret detail'))).toBe('Something went wrong. Refresh and try again.');
});
