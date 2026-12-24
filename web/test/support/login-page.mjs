import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

export const html = readFileSync(new URL('../../login.html', import.meta.url), 'utf8');
const credential = new URL('../../../desktop/control-credential.mjs', import.meta.url).href;
const source = readFileSync(new URL('../../login.mjs', import.meta.url), 'utf8').replace("'/control-credential.mjs'", `'${credential}'`);
export const TOKEN = 'T'.repeat(43);
let loads = 0;

/** Runs the real login.mjs against a small page. */
export async function page(t, { hash = '', login = async _init => ({ ok: false, status: 401, json: async () => ({ detail: 'Not accepted.' }) }) } = {}) {
  const nodes = {}; const state = { focused: null, replaced: null };
  for (const id of ['login-form', 'login-token', 'login-file', 'login-message', 'login-submit']) {
    assert.ok(html.includes(`id="${id}"`), id);
    nodes[id] = { id, value: '', files: [], textContent: '', disabled: false, listeners: {},
      addEventListener(name, handler) { this.listeners[name] = handler; }, focus() { state.focused = id; } };
  }
  nodes['login-message'].hidden = true;
  nodes['login-form'].reset = () => { nodes['login-token'].value = ''; nodes['login-file'].files = []; };
  const globals = {
    document: { getElementById: id => nodes[id], documentElement: { dataset: {} } },
    location: { hash, replace(path) { state.replaced = path; } },
    localStorage: { getItem: () => null }, matchMedia: () => ({ matches: false }),
    fetch: async (path, init) => path === '/web/auth/login' ? login(init) : { ok: false },
  };
  for (const [name, value] of Object.entries(globals)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
    t.after(() => { if (before) Object.defineProperty(globalThis, name, before); else delete globalThis[name]; });
  }
  await import(`data:text/javascript,${encodeURIComponent(`${source}\n// ${loads++}`)}`);
  return { nodes, state, submit: () => nodes['login-form'].listeners.submit({ preventDefault() {} }) };
}
