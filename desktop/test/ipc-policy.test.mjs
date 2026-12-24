import assert from 'node:assert/strict';
import { test } from 'node:test';
import { ConnectionError } from '../connection.mjs';
import { safeIpcError, validateSender } from '../ipc-policy.mjs';

test('only the main frame of the owned application window can invoke privileged methods', () => {
  const frame = { url: 'tessera://app/index.html' };
  const contents = { mainFrame: frame };
  const window = { webContents: contents };
  validateSender({ sender: contents, senderFrame: frame }, window);
  assert.throws(() => validateSender({ sender: {}, senderFrame: frame }, window));
  assert.throws(() => validateSender({ sender: contents, senderFrame: { url: frame.url } }, window));
  frame.url = 'https://example.test/';
  assert.throws(() => validateSender({ sender: contents, senderFrame: frame }, window));
  assert.throws(() => validateSender({ sender: contents, senderFrame: frame }, null));
});

test('filesystem errors keep their code but never a local path', () => {
  for (const code of ['EACCES', 'ENOENT', 'ELOOP']) {
    const raw = Object.assign(new Error(`${code}: failed, open '/home/example/secret.header'`), { code, path: '/home/example/secret.header' });
    const safe = safeIpcError(raw);
    assert.equal(safe.message, `The file could not be read or written (${code}). Check its permissions and location, then try again.`);
    assert.doesNotMatch(`${safe.stack} ${JSON.stringify(safe)}`, /example|secret\.header/);
    assert.equal(safe.cause, undefined);
  }
});

test('application errors pass through unchanged', () => {
  for (const error of [new Error('Select a private, owner-readable regular credential header file (chmod 600).'),
    new ConnectionError('Control request failed (403).'),
    Object.assign(new Error('Choose a kubeconfig again.'), { code: 'invalid' })]) {
    assert.equal(safeIpcError(error), error);
  }
  assert.equal(safeIpcError(undefined), undefined);
});
