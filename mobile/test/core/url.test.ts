import { describe, expect, it } from 'vitest';
import { classifyHost, normalizeEndpoint } from '../../src/core/url';

const strict = (value: string) => normalizeEndpoint(value, { allowInsecureHttp: false });
const http = (value: string) => normalizeEndpoint(value, { allowInsecureHttp: true });

describe('normalizeEndpoint', () => {
  it.each(['https://control.example.test', 'https://control.example.test/', 'https://Control.Example.test:8443', 'https://control.example.test:443/', 'HTTPS://tessera.example.test',
    'https://100.64.0.1:8443', 'https://[FD7A:115C:A1E0::1]:9000/', 'https://[::1]', 'https://[1:0:0:2:0:0:0:3]'])('accepts %s like the platform URL parser', value => {
    expect(strict(value)).toBe(new URL(value).origin);
  });
  it.each(['', ' ', 'control.example.test', 'ftp://control.example.test', 'https://user@control.example.test', 'https://user:pw@control.example.test', 'https://control.example.test/api',
    'https://control.example.test?x=1', 'https://control.example.test#x', 'https://control.example.test/?', 'https://con trol.example.test', ' https://control.example.test',
    'https://control.example.test\n', 'https://', 'https://:8080', 'https://a..b', 'https://.a', 'https://a:0', 'https://a:65536', 'https://a:port', 'https://a:', 'https://exämple.test',
    'https://256.1.1.1', 'https://1.2.3', 'https://[::1', 'https://a%2eb', 'https://control.example.test\\@evil.test'])('refuses %j', value => {
    expect(() => strict(value)).toThrow();
  });
  it.each(['http://127.0.0.1:8765', 'http://100.64.0.1', 'http://localhost', 'http://control.example.test'])('refuses %s without the opt-in', value => { expect(() => strict(value)).toThrow(); });
  it.each(['http://127.0.0.1:8765', 'http://localhost', 'http://[::1]:80', 'http://100.64.0.0', 'http://100.100.1.2:8765', 'http://100.127.255.255', 'http://[fd7a:115c:a1e0::1]',
    'http://[fd7a:115c:a1e0:0:0:0:0:1]:8765'])('accepts %s with the opt-in', value => { expect(http(value)).toBe(new URL(value).origin); });
  it.each(['http://100.63.255.255', 'http://100.128.0.0', 'http://10.0.0.1', 'http://192.168.1.1', 'http://[fd7a:115c:a1e1::1]', 'http://[fd7a:115c::1]', 'http://[fd7a:115c:a1e0::1::2]',
    'http://[::ffff:100.64.0.1]', 'http://[::ffff:6440:1]', 'http://host.example.test', 'http://control.example.test', 'http://127.0.0.2', 'http://localhost.example.test'])('refuses %s even with the opt-in', value => {
    expect(() => http(value)).toThrow();
  });
  it('classifies hosts', () => {
    expect(['localhost', '100.64.0.1', '[fd7a:115c:a1e0::1]', 'tessera.example.test', '8.8.8.8'].map(classifyHost)).toEqual(['loopback', 'tailnet', 'tailnet', 'public', 'public']);
  });
});
