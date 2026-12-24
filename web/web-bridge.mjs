// Browser entry. Runs before renderer.mjs, which reads `window.tessera` when it is evaluated,
// so the bridge must be installed synchronously here.
import { installBuffer } from '/web/shims/buffer.mjs';
import { ControlConnection } from '/connection.mjs';
import { createBridge } from '/web/bridge-core.mjs';

const DOWNLOAD_URL_LIFETIME_MS = 60000;

function saveBlob(bytes, filename, type) {
  const url = URL.createObjectURL(new Blob([bytes], { type }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.append(link);
  link.click();
  link.remove();
  // Safari reads the blob after the click returns.
  setTimeout(() => URL.revokeObjectURL(url), DOWNLOAD_URL_LIFETIME_MS);
}

installBuffer();
const { api, link } = createBridge({
  ControlConnection,
  fetchImpl: (...args) => fetch(...args),
  origin: location.origin,
  navigate: path => location.assign(path),
  saveBlob,
  subtle: globalThis.crypto?.subtle ?? null,
});
Object.defineProperty(window, 'tessera', { value: api, writable: false, configurable: false });
Object.defineProperty(window, 'tesseraWebLink', { value: link, writable: false, configurable: false });
