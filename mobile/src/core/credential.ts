import { UserError } from './errors';

/** Port of desktop/control-credential.mjs. Same patterns and messages. */
export const MAX_CREDENTIAL_HEADER_BYTES = 4120;

export function validControlToken(token: unknown): token is string {
  return typeof token === 'string' && /^[A-Za-z0-9_-]{43,4096}$/.test(token) &&
    !/^(salad|sld[_-]|sk[_-]|ai_gateway)/i.test(token);
}

export function parseCredentialHeader(header: unknown): string {
  const match = typeof header === 'string' ? /^Authorization: Bearer ([A-Za-z0-9_-]{43,4096})\r?\n?$/.exec(header) : null;
  const token = match?.[1];
  if (!validControlToken(token)) {
    throw new UserError('Select a control-plane credential header (43–4096 URL-safe token characters), not a provider key.');
  }
  return token;
}

/** Explicit token-only mode; the format of an input is never guessed. */
export function parseControlTokenFile(contents: unknown): string {
  if (typeof contents !== 'string' || !/^[A-Za-z0-9_-]{43,4096}\n?$/.test(contents)) {
    throw new UserError('Select a private control-token file, not a provider key or header.');
  }
  const token = contents.endsWith('\n') ? contents.slice(0, -1) : contents;
  if (!validControlToken(token)) throw new UserError('Select a control-plane token, not a provider key.');
  return token;
}

export type CredentialMode = 'file' | 'header' | 'token';

export function parseCredential(mode: CredentialMode, text: string): string {
  return mode === 'token' ? parseControlTokenFile(text) : parseCredentialHeader(text);
}
