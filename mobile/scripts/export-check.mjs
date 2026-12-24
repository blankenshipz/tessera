// Bundles the app for iOS and Android with Metro and checks the result. Nothing is kept.
// Usage: npm run export:check
import { spawn } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { isAbsolute, join, relative } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const PLATFORMS = ['ios', 'android'];
const project = fileURLToPath(new URL('..', import.meta.url));
const output = mkdtempSync(join(tmpdir(), 'tessera-mobile-export-'));

// npx does not pass signals on to Expo, which would keep writing after the cleanup below. So the
// export runs in its own process group, and an interruption ends the whole group first.
const grouped = process.platform !== 'win32';
let child = null;
let interrupted = null;
function killExport(signal) {
  if (!child?.pid) return false;
  try { return grouped ? process.kill(-child.pid, signal) : child.kill(signal); } catch { return false; }
}
for (const signal of ['SIGINT', 'SIGTERM']) {
  process.on(signal, () => { interrupted ??= signal; killExport(signal); });
}

async function run(command, args, options) {
  child = spawn(command, args, { ...options, detached: grouped });
  const result = await new Promise((resolve, reject) => {
    child.on('error', reject);
    child.on('exit', (status, signal) => resolve({ status, signal }));
  });
  if (interrupted && grouped) {
    const deadline = Date.now() + 5000;
    while (killExport(0) && Date.now() < deadline) await delay(50);
    if (killExport('SIGKILL')) await delay(200);
  }
  child = null;
  return result;
}

function bundleSize(metadata, platform) {
  const bundle = metadata.fileMetadata?.[platform]?.bundle;
  if (typeof bundle !== 'string' || !bundle) throw new Error(`metadata.json lists no ${platform} bundle.`);
  const path = join(output, bundle);
  const inside = relative(output, path);
  if (inside.startsWith('..') || isAbsolute(inside)) throw new Error(`The ${platform} bundle is outside the export.`);
  const file = statSync(path, { throwIfNoEntry: false });
  if (!file?.isFile() || file.size === 0) throw new Error(`The ${platform} bundle is missing or empty: ${bundle}`);
  return { bundle, size: file.size };
}

try {
  const args = ['--no-install', 'expo', 'export', ...PLATFORMS.flatMap(name => ['--platform', name]), '--output-dir', output];
  const result = await run('npx', args, { cwd: project, stdio: 'inherit',
    env: { ...process.env, CI: '1' }, shell: process.platform === 'win32' });
  if (interrupted) throw new Error(`interrupted (${interrupted}).`);
  if (result.status !== 0) throw new Error(`expo export failed (${result.signal ?? `exit ${result.status}`}).`);
  const metadata = JSON.parse(readFileSync(join(output, 'metadata.json'), 'utf8'));
  const bundles = PLATFORMS.map(platform => ({ platform, ...bundleSize(metadata, platform) }));
  console.log('\nExport check passed:');
  for (const { platform, bundle, size } of bundles) console.log(`  ${platform}: ${bundle} (${(size / 1024 / 1024).toFixed(2)} MiB)`);
} catch (error) {
  console.error(`\nExport check failed: ${error.message}`);
  process.exitCode = 1;
} finally {
  rmSync(output, { recursive: true, force: true, maxRetries: 3 });
}
if (interrupted) {
  // End by the same signal, so that the caller sees an interruption.
  process.removeAllListeners(interrupted);
  process.kill(process.pid, interrupted);
}
