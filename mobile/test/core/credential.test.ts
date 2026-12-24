import { describe, expect, it } from 'vitest';
import { parseControlTokenFile, parseCredential, parseCredentialHeader, validControlToken } from '../../src/core/credential';
import { desktop, hasDesktop } from '../desktop';
import { makeToken } from '../fakes';

const token = makeToken(); const header = `Authorization: Bearer ${token}`;
const PREFIXES = ['salad', 'sld_', 'sld-', 'sk_', 'sk-', 'ai_gateway', 'SK-', 'Salad', 'AI_Gateway'];
const badHeaders = [` ${header}`, `Authorization: bearer ${token}`, `${header}\n${header}`, `${header} x`, `${header}\n\n`, `Authorization: Bearer ${'A'.repeat(42)}`,
  `Authorization: Bearer ${'A'.repeat(4097)}`, token, '', ...PREFIXES.map(prefix => `Authorization: Bearer ${prefix}${token}`)];
const badTokens = [header, `${token}\r\n`, `${token}\n\n`, ` ${token}`, 'A'.repeat(42), '', ...PREFIXES.map(prefix => `${prefix}${token}`)];

describe('credential parsing', () => {
  it.each(['', '\n', '\r\n'])('reads a header ending in %j', ending => { expect(parseCredentialHeader(header + ending)).toBe(token); });
  it('reads a token file', () => { expect(parseControlTokenFile(token)).toBe(token); expect(parseControlTokenFile(`${token}\n`)).toBe(token); });
  it('refuses malformed or provider input without repeating it', () => {
    for (const [parse, inputs] of [[parseCredentialHeader, badHeaders], [parseControlTokenFile, badTokens]] as const) {
      for (const input of inputs) {
        let message = '';
        try { parse(input); } catch (error) { message = (error as Error).message; }
        expect(message, input.slice(0, 30)).not.toBe('');
        expect(message).not.toContain('A'.repeat(20));
      }
    }
  });
  it('never guesses the format', () => {
    expect(() => parseCredential('token', header)).toThrow();
    expect(() => parseCredential('header', token)).toThrow();
    expect(parseCredential('file', `${header}\n`)).toBe(token);
  });
  it.skipIf(!hasDesktop)('matches desktop/control-credential.mjs', async () => {
    const original = await desktop('control-credential.mjs');
    const outcome = (parse: (value: string) => unknown, value: string) => { try { return parse(value); } catch (error) { return (error as Error).message; } };
    for (const value of [header, `${header}\n`, `${header}\r\n`, token, `${token}\n`, ...badHeaders, ...badTokens]) {
      expect(outcome(parseCredentialHeader, value)).toBe(outcome(original.parseCredentialHeader, value));
      expect(outcome(parseControlTokenFile, value)).toBe(outcome(original.parseControlTokenFile, value));
      expect(validControlToken(value)).toBe(original.validControlToken(value));
    }
  });
});
