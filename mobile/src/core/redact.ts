/** Second line of defence: nothing token-shaped may reach an error, a notice or storage. */
const BEARER = /Bearer\s+\S+/gi;
const TOKEN_RUN = /[A-Za-z0-9_-]{43,}/g;

export function redact(text: string, token?: string | null): string {
  let result = text;
  if (token) result = result.split(token).join('[redacted]');
  return result.replace(BEARER, 'Bearer [redacted]').replace(TOKEN_RUN, '[redacted]');
}

export function hasTokenRun(text: string): boolean {
  return /[A-Za-z0-9_-]{43,}/.test(text);
}
