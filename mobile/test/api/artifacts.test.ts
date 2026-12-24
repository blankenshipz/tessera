import { createHash } from 'node:crypto';
import { expect, it, vi } from 'vitest';
import { INTEGRITY_ERROR, shareReleasedArtifact } from '../../src/api/artifacts';
import { ARTIFACT_LIMIT } from '../../src/api/client';
import { MESSAGES } from '../../src/core/errors';
import { digest, signedIn, type Reply } from '../fakes';

const content = new Uint8Array([1, 2, 3, 250]); const sha256 = createHash('sha256').update(content).digest('hex');
const PATH = 'GET /artifact-manifests/m1/artifacts/a1/content';
async function setup(reply: Reply) {
  const made = await signedIn({ routes: { [PATH]: reply } });
  const share = (current = () => true) => shareReleasedArtifact({ api: made.app.session.api, sink: made.platform, current, manifestId: 'm1', artifactId: 'a1' });
  return { ...made, share };
}
it('shares bytes that match the header digest', async () => {
  const { share, shared } = await setup({ bytes: content, headers: { 'x-tessera-artifact-sha256': sha256 } });
  expect(await share()).toEqual({ status: 'shared', sha256 });
  expect(shared).toEqual([{ name: 'tessera-artifact-a1', content }]);
});
it.each([['a different digest', digest('b')], ['no digest', undefined], ['a malformed digest', 'abc'], ['an upper-case digest', sha256.toUpperCase()]])('shares nothing with %s', async (_name, header) => {
  const { share, shared } = await setup({ bytes: content, headers: header ? { 'x-tessera-artifact-sha256': header } : {} });
  await expect(share()).rejects.toThrow(INTEGRITY_ERROR); expect(shared).toEqual([]);
});
it.each([false, true])('refuses more than 64 MiB, declared or real (stream: %s)', async stream => {
  const good = { 'x-tessera-artifact-sha256': sha256 };
  for (const reply of [{ bytes: content, headers: { ...good, 'content-length': String(ARTIFACT_LIMIT + 1) }, stream }, { bytes: new Uint8Array(ARTIFACT_LIMIT + 1), headers: good, stream }]) {
    const { share, shared } = await setup(reply);
    await expect(share()).rejects.toThrow(MESSAGES.artifactTooLarge); expect(shared).toEqual([]);
  }
});
it.each([0, 1, 2, 3])('shares nothing when the context changed at check %i', async at => {
  const { share, shared } = await setup({ bytes: content, headers: { 'x-tessera-artifact-sha256': sha256 } }); let checks = 0;
  expect((await share(() => checks++ < at)).status).toBe('stale'); expect(shared).toEqual([]);
});
it('refuses bad identifiers before a request', async () => {
  const retrieve = vi.fn(); const sink = { sha256: vi.fn(), shareFile: vi.fn() };
  await expect(shareReleasedArtifact({ api: { retrieveReleasedArtifact: retrieve }, sink, current: () => true, manifestId: '../m', artifactId: 'a1' })).rejects.toThrow('valid released artifact');
  expect(retrieve).not.toHaveBeenCalled();
});
