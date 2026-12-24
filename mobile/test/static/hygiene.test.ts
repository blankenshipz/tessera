import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ConfigContext, ExpoConfig } from 'expo/config';

const root = fileURLToPath(new URL('../../', import.meta.url));
const SKIP = ['node_modules', '.expo', 'dist', 'ios', 'android', 'coverage'];
const walk = (directory: string): string[] => readdirSync(directory).filter(name => !SKIP.includes(name)).flatMap(name => { const path = join(directory, name); return statSync(path).isDirectory() ? walk(path) : [path]; });
const files = walk(root).map(path => ({ name: relative(root, path), text: /\.png$/.test(path) ? '' : readFileSync(path, 'utf8') }));
const source = files.filter(file => /^(src\/.*|App|index)\.?.*\.tsx?$/.test(file.name));
const imports = (text: string) => [...text.matchAll(/(?:from|import|require\()\s*'([^']+)'/g)].map(match => match[1]!);
const importers = (module: string) => source.filter(file => imports(file.text).includes(module)).map(file => file.name);

describe('source rules', () => {
  it('sees the source', () => { expect(source.length).toBeGreaterThan(100); expect(source.some(file => file.name.startsWith('src/features/experiments/'))).toBe(true); });
  it('writes no logs', () => { expect(source.filter(file => /\bconsole\s*[.[]/.test(file.text)).map(file => file.name)).toEqual([]); });
  it('has one importer of each store', () => { expect(importers('@react-native-async-storage/async-storage')).toEqual(['src/platform/kv.ts']); expect(importers('expo-secure-store')).toEqual(['src/platform/secureStore.ts']); });
  it('keeps native modules out of the logic layers', () => {
    const native = (module: string) => /^(react-native|expo|@react-native)/.test(module); const allowed = /^(src\/platform\/.*|src\/ui\/.*|src\/navigation\/Navigator\.tsx|src\/features\/.*\.tsx|App\.tsx|index\.ts)$/;
    expect(source.filter(file => imports(file.text).some(native) && !allowed.test(file.name)).map(file => file.name)).toEqual([]);
  });
  it('keeps screens and components out of the logic layers', () => {
    const logic = source.filter(file => /^src\/(core|api|session|sync)\//.test(file.name) || /(controller|model|detect|ledgerCheck)\.ts$/.test(file.name)); expect(logic.length).toBeGreaterThan(30);
    expect(logic.filter(file => imports(file.text).some(module => /Screen$|\/navigation\/|\/ui\/(?!form$)/.test(module))).map(file => file.name)).toEqual([]);
  });
  it('reads the token only in the session layer', () => { expect(source.filter(file => /connection\.token\b/.test(file.text) && !/^src\/(api\/client|session\/session)\.ts$/.test(file.name)).map(file => file.name)).toEqual([]); });
  it('opens no link and renders no markup', () => { expect(source.filter(file => /\bLinking\.|WebView|dangerouslySetInnerHTML|\beval\(/.test(file.text)).map(file => file.name)).toEqual([]); });
});

describe('app config', () => {
  const NAMES = ['EXPO_OWNER', 'EAS_PROJECT_ID', 'TESSERA_MOBILE_IOS_BUNDLE_ID', 'TESSERA_MOBILE_ANDROID_PACKAGE', 'TESSERA_MOBILE_ALLOW_CLEARTEXT'];
  const read = async (environment: Record<string, string> = {}) => {
    for (const name of NAMES) vi.stubEnv(name, environment[name] ?? ''); const { default: build } = await import('../../app.config'); return build({ config: {} } as unknown as ConfigContext) as ExpoConfig;
  };
  const cleartext = (config: ExpoConfig) => (config.plugins as [string, { android?: { usesCleartextTraffic?: boolean } }][]).find(([name]) => name === 'expo-build-properties')![1].android!.usesCleartextTraffic;
  afterEach(() => { vi.unstubAllEnvs(); });
  it('names no account and permits no cleartext by default', async () => {
    const config = await read(); expect(config).not.toHaveProperty('owner'); expect(config.extra).toEqual({ cleartextBuild: false }); expect(config).not.toHaveProperty('scheme'); expect(config).not.toHaveProperty('updates');
    expect([config.ios!.bundleIdentifier, config.android!.package]).toEqual(['com.example.tessera', 'com.example.tessera']); expect(config.platforms).toEqual(['ios', 'android']); expect(config.android!.allowBackup).toBe(false);
    expect(config.ios).not.toHaveProperty('infoPlist'); expect(cleartext(config)).toBe(false);
  });
  it('takes identity and cleartext from the environment', async () => {
    const config = await read({ EXPO_OWNER: 'someone', EAS_PROJECT_ID: 'project', TESSERA_MOBILE_ALLOW_CLEARTEXT: '1', TESSERA_MOBILE_IOS_BUNDLE_ID: 'org.example.ios' });
    expect(config).toMatchObject({ owner: 'someone', extra: { cleartextBuild: true, eas: { projectId: 'project' } }, ios: { bundleIdentifier: 'org.example.ios', infoPlist: { NSAppTransportSecurity: { NSAllowsArbitraryLoads: true } } } }); expect(cleartext(config)).toBe(true);
  });
  it('commits no account identifiers for EAS', () => { expect(files.find(file => file.name === 'eas.json')!.text).not.toMatch(/projectId|appleId|ascAppId|appleTeamId|serviceAccount|"submit"/); });
});

describe('published text', () => {
  const guide = { name: 'docs/mobile-app.md', text: readFileSync(join(root, '../docs/mobile-app.md'), 'utf8') };
  // Registry integrity hashes are token-shaped; the lock file is checked for its hosts instead.
  const published = [...files.filter(file => file.name !== 'package-lock.json'), guide];
  const found = (pattern: RegExp, ok: (match: string) => boolean) => published.flatMap(file => [...file.text.matchAll(pattern)].filter(match => !ok(match[0])).map(match => `${file.name}: ${match[0]}`));
  it('uses only example tailnet addresses', () => {
    const examples = ['100.64.0.0', '100.64.0.1', '100.100.1.2', '100.127.255.255']; expect(found(/\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b/g, match => examples.includes(match))).toEqual([]);
    expect(found(/fd7a:115c:a1e[0][0-9a-f:]*/gi, match => /^fd7a:115c:a1e[0]:(:|:1|:1::2|0:0:0:0:1)$/i.test(match))).toEqual([]); expect(found(/[a-z0-9-]+(?:\.[a-z0-9-]+)*\.ts\.net\b/gi, match => /(^|\.)example\.ts\.net$/i.test(match))).toEqual([]);
  });
  it('contains nothing token-shaped', () => { expect(found(/[A-Za-z0-9_-]{43,}/g, match => /^-+$/.test(match))).toEqual([]); });
  it('contains no mail address or home directory', () => { expect(found(/[\w.+-]+@[\w-]+\.[a-z]{2,}\b/gi, match => /^(user|pw)@control\.example$/.test(match))).toEqual([]); expect(found(/\/(?:home|Users)\/[a-z][\w-]*/g, () => false)).toEqual([]); });
  it('installs from the public registry only', () => { const hosts = [...files.find(file => file.name === 'package-lock.json')!.text.matchAll(/"resolved": "https?:\/\/([^/"]+)/g)].map(match => match[1]); expect([...new Set(hosts)]).toEqual(['registry.npmjs.org']); });
});
