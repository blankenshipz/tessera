import { UserError } from './errors';

/** Strict endpoint parser. The Hermes URL implementation is deliberately not relied on. */
export type HostClass = 'loopback' | 'tailnet' | 'public';

interface Endpoint { scheme: 'http' | 'https'; host: string; port: number | null; origin: string }

export const HTTP_WARNING =
  'Traffic to this address is not encrypted by the app. Use only on your tailnet or on this device.';

function fail(message: string): never { throw new UserError(message); }

function parseIPv4(host: string): number[] | null {
  const parts = host.split('.');
  if (parts.length !== 4) return null;
  const octets: number[] = [];
  for (const part of parts) {
    if (!/^(0|[1-9][0-9]{0,2})$/.test(part) || Number(part) > 255) return null;
    octets.push(Number(part));
  }
  return octets;
}

/** Eight 16-bit groups, or null. Embedded IPv4 notation and zone identifiers are refused. */
export function parseIPv6(text: string): number[] | null {
  if (!/^[0-9a-f:]+$/i.test(text)) return null;
  const halves = text.split('::');
  if (halves.length > 2) return null;
  const groups = (half: string): number[] | null => {
    if (half === '') return [];
    const result: number[] = [];
    for (const group of half.split(':')) {
      if (!/^[0-9a-f]{1,4}$/i.test(group)) return null;
      result.push(parseInt(group, 16));
    }
    return result;
  };
  const head = groups(halves[0] ?? '');
  if (!head) return null;
  if (halves.length === 1) return head.length === 8 ? head : null;
  const tail = groups(halves[1] ?? '');
  if (!tail || head.length + tail.length > 7) return null;
  return [...head, ...new Array<number>(8 - head.length - tail.length).fill(0), ...tail];
}

/** RFC 5952 form, which is also what the URL standard serializes. */
function formatIPv6(groups: number[]): string {
  let start = -1; let length = 1;
  for (let index = 0; index < 8; index++) {
    let end = index;
    while (end < 8 && groups[end] === 0) end++;
    if (end - index > length) { start = index; length = end - index; }
    if (end > index) index = end;
  }
  const hex = (part: number[]) => part.map(group => group.toString(16)).join(':');
  return start < 0 ? hex(groups) : `${hex(groups.slice(0, start))}::${hex(groups.slice(start + length))}`;
}

function parseHost(host: string): string {
  if (host.startsWith('[')) {
    const groups = host.endsWith(']') ? parseIPv6(host.slice(1, -1)) : null;
    return groups ? `[${formatIPv6(groups)}]` : fail('The IPv6 address in this URL is not valid.');
  }
  const lower = host.toLowerCase();
  const labels = lower.split('.');
  if (!lower || lower.length > 253 || labels.some(label => !label)) fail('The host name is missing or has an empty label.');
  if (labels.some(label => !/^[a-z0-9_-]{1,63}$/.test(label))) fail('The host name may use only ASCII letters, digits, hyphens and dots.');
  // The URL standard reads a trailing numeric label as an IPv4 address in several notations.
  // Only plain dotted-quad form is accepted here.
  if (/^([0-9]+|0x[0-9a-f]*)$/.test(labels[labels.length - 1] ?? '') && !parseIPv4(lower)) {
    fail('The IPv4 address in this URL is not valid.');
  }
  return lower;
}

function parseEndpoint(value: string): Endpoint {
  if (typeof value !== 'string' || !value) fail('Enter the control-plane URL.');
  if (/[^\x21-\x7e]/.test(value)) fail('The URL may not contain spaces, control characters or non-ASCII characters.');
  const match = /^(https?):\/\/([^/?#\\]*)(.*)$/i.exec(value);
  if (!match) fail('Start the URL with https://, or http:// for a tailnet or loopback address.');
  const scheme = match[1]!.toLowerCase() as 'http' | 'https';
  const authority = match[2]!; const rest = match[3]!;
  if (authority.includes('@')) fail('Do not put credentials in the URL.');
  if (rest !== '' && rest !== '/') fail('Enter the server address only, without a path, query or fragment.');
  const split = /^(\[[^\]]*\]|[^:]*)(?::([0-9]{1,5}))?$/.exec(authority);
  if (!split) fail('The host or port in this URL is not valid.');
  const host = parseHost(split[1]!);
  let port: number | null = null;
  if (split[2] !== undefined) {
    port = Number(split[2]);
    if (port < 1 || port > 65535) fail('The port must be between 1 and 65535.');
    if (port === (scheme === 'https' ? 443 : 80)) port = null;
  }
  return { scheme, host, port, origin: `${scheme}://${host}${port === null ? '' : `:${port}`}` };
}

export function classifyHost(host: string): HostClass {
  const lower = host.toLowerCase();
  if (lower === 'localhost' || lower === '127.0.0.1') return 'loopback';
  if (lower.startsWith('[') && lower.endsWith(']')) {
    const groups = parseIPv6(lower.slice(1, -1));
    if (!groups) return 'public';
    if (groups.every((group, index) => group === (index === 7 ? 1 : 0))) return 'loopback';
    return groups[0] === 0xfd7a && groups[1] === 0x115c && groups[2] === 0xa1e0 ? 'tailnet' : 'public';
  }
  const octets = parseIPv4(lower);
  return octets && octets[0] === 100 && octets[1]! >= 64 && octets[1]! <= 127 ? 'tailnet' : 'public';
}

export function normalizeEndpoint(value: string, { allowInsecureHttp }: { allowInsecureHttp: boolean }): string {
  const endpoint = parseEndpoint(value);
  if (endpoint.scheme === 'http') {
    if (classifyHost(endpoint.host) === 'public') {
      fail('HTTP is allowed only for loopback or a literal tailnet IP address. Use HTTPS for this host.');
    }
    if (!allowInsecureHttp) fail('This is an unencrypted HTTP address. Turn on “Allow HTTP” for this profile, or use HTTPS.');
  }
  return endpoint.origin;
}

/** The host class of a typed URL, or null while it is not yet a valid endpoint. */
export function endpointClass(value: string): HostClass | null {
  try { return classifyHost(parseEndpoint(value).host); } catch { return null; }
}

/** Origin of an absolute URL reported by the platform, or null when it cannot be read. */
export function originOf(url: string): string | null {
  const match = /^(https?:\/\/[^/?#\\]*)/i.exec(url);
  try { return match ? parseEndpoint(match[1]!).origin : null; } catch { return null; }
}
