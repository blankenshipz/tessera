import assert from 'node:assert/strict';
import { createHash, webcrypto } from 'node:crypto';
import test from 'node:test';
import { ControlConnection } from '../../desktop/connection.mjs';
import { createBridge } from '../bridge-core.mjs';
import { desktopOnlyMethods } from '../bridge-methods.mjs';

const json = body => new Response(JSON.stringify(body));
const ledger = { completeness: 'complete_in_scope_study_ledger', study: { id: 's1', project_id: 'p1' },
  variants: [], sources: [], findings: [], corrections: [], events: [] };
const CONTENT = '/web/api/artifact-manifests/m1/artifacts/a1/content';

async function connected(routes = {}, subtle = webcrypto.subtle) {
  const saved = [];
  const table = { '/web/auth/session': () => json({ csrf: 'c' }),
    '/web/api/me': () => json({ principal_id: 'o', org_id: 'g' }), ...routes };
  const { api, connection } = createBridge({ ControlConnection, origin: 'https://web.test', subtle, navigate() {},
    saveBlob: (bytes, name, type) => saved.push({ bytes, name, type }), fetchImpl: async path => table[path]() });
  const { id } = await api.connect({ name: 'w' });
  return { api, connection, id, saved };
}
const artifact = (bytes, sha256) => () => new Response(bytes, { headers: { 'x-tessera-artifact-sha256': sha256 } });

test('a study export is validated and handed to the browser', async () => {
  const { api, id, saved } = await connected({ '/web/api/studies/s1/export': () => json(ledger) });
  await api.studySelection(id, 's1', 3, 'p1');
  assert.deepEqual(await api.saveStudyExport(id, 's1', 3), { status: 'saved', basename: 'tessera-study-s1.json' });
  assert.equal(new TextDecoder().decode(saved[0].bytes), `${JSON.stringify(ledger)}\n`);
  assert.equal(saved[0].type, 'application/json');
});

test('a study export for another selection is stale', async () => {
  const { api, id, saved } = await connected();
  await api.studySelection(id, 's1', 3, 'p1');
  assert.deepEqual(await api.saveStudyExport(id, 's1', 4), { status: 'stale' });
  assert.equal(saved.length, 0);
});

test('incomplete, foreign and oversized study ledgers are refused', async () => {
  for (const [body, message] of [
    [{ ...ledger, completeness: 'partial' }, /complete selected study/],
    [{ ...ledger, study: { id: 's1', project_id: 'other' } }, /complete selected study/],
    [{ ...ledger, events: new Array(1001).fill(0) }, /complete selected study/],
  ]) {
    const { api, id, saved } = await connected({ '/web/api/studies/s1/export': () => json(body) });
    await api.studySelection(id, 's1', 1, 'p1');
    await assert.rejects(api.saveStudyExport(id, 's1', 1), message);
    assert.equal(saved.length, 0);
  }
  // The transport already refuses a larger reply, so the byte limit is checked on its own.
  const { api, connection, id, saved } = await connected();
  connection.studyExport = async () => ({ ...ledger, events: ['x'.repeat(4 * 1024 * 1024)] });
  await api.studySelection(id, 's1', 1, 'p1');
  await assert.rejects(api.saveStudyExport(id, 's1', 1), /byte limit/);
  assert.equal(saved.length, 0);
});

test('an experiment export must be the selected experiment', async () => {
  const good = await connected({ '/web/api/experiments/e1/export': () => json({ experiment: { id: 'e1' } }) });
  assert.deepEqual(await good.api.saveExperimentExport(good.id, 'e1'),
    { status: 'saved', basename: 'tessera-experiment-e1.json' });
  const bad = await connected({ '/web/api/experiments/e1/export': () => json({ experiment: { id: 'e2' } }) });
  await assert.rejects(bad.api.saveExperimentExport(bad.id, 'e1'), /selected experiment/);
  await assert.rejects(bad.api.saveExperimentExport(bad.id, '../e1'), /valid experiment/);
  assert.equal(bad.saved.length, 0);
});

test('released artifact bytes are verified before download', async () => {
  const bytes = Buffer.from('exact bytes');
  const sha256 = createHash('sha256').update(bytes).digest('hex');
  const { api, id, saved } = await connected({ [CONTENT]: artifact(bytes, sha256) });
  assert.deepEqual(await api.saveReleasedArtifact(id, 'm1', 'a1'),
    { status: 'saved', basename: 'tessera-artifact-a1', sha256 });
  assert.equal(Buffer.compare(Buffer.from(saved[0].bytes), bytes), 0);
});

test('a digest mismatch or missing digest saves nothing', async () => {
  for (const digest of ['0'.repeat(64), '']) {
    const { api, id, saved } = await connected({ [CONTENT]: artifact('bytes', digest) });
    await assert.rejects(api.saveReleasedArtifact(id, 'm1', 'a1'), /integrity/);
    assert.equal(saved.length, 0);
  }
});

test('without crypto.subtle the artifact is refused before it is fetched', async () => {
  const { api, id } = await connected({ [CONTENT]: () => assert.fail('must not fetch') }, null);
  await assert.rejects(api.saveReleasedArtifact(id, 'm1', 'a1'),
    { message: 'Artifact download needs HTTPS so the bytes can be verified.' });
});

test('desktop-only methods say so', async () => {
  const { api, id } = await connected();
  for (const [name, reason] of Object.entries(desktopOnlyMethods)) {
    assert.match(reason, /^Desktop-only: /);
    await assert.rejects(api[name](id), { message: reason });
  }
  assert.equal(api.namespaceSelectKubeconfig, undefined);
});
