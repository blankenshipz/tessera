import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const html = readFileSync(new URL('../login.html', import.meta.url), 'utf8');
const css = readFileSync(new URL('../mobile.css', import.meta.url), 'utf8');
const credential = new URL('../../desktop/control-credential.mjs', import.meta.url).href;
const source = readFileSync(new URL('../login.mjs', import.meta.url), 'utf8').replace("'/control-credential.mjs'", `'${credential}'`);
const TOKEN = 'T'.repeat(43);
let loads = 0;

/** Runs the real login.mjs against a small page. */
async function page(t, { hash = '', login = async () => ({ ok: false, status: 401, json: async () => ({ detail: 'Not accepted.' }) }) } = {}) {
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
    fetch: async path => path === '/web/auth/login' ? login() : { ok: false },
  };
  for (const [name, value] of Object.entries(globals)) {
    const before = Object.getOwnPropertyDescriptor(globalThis, name);
    Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
    t.after(() => { if (before) Object.defineProperty(globalThis, name, before); else delete globalThis[name]; });
  }
  await import(`data:text/javascript,${encodeURIComponent(`${source}\n// ${loads++}`)}`);
  return { nodes, state, submit: () => nodes['login-form'].listeners.submit({ preventDefault() {} }) };
}

test('sign-in fields are labelled and described by the announced error', () => {
  assert.match(html, /<html lang="en">/);
  assert.match(html, /id="login-message"[^>]*role="alert"/);
  for (const id of ['login-token', 'login-file']) {
    assert.ok(html.includes(`<label for="${id}">`), id);
    assert.match(html, new RegExp(`<input id="${id}"[^>]*aria-describedby="login-message"`));
  }
  assert.match(html, /<form [^>]*aria-labelledby="login-heading"/);
  assert.match(html, /<h2 id="login-heading">/);
  assert.match(css, /\.web-login input, \.web-login button \{ min-height: 44px; font-size: 16px; \}/);
});

test('a rejected token is announced, cleared and returns focus to its field', async t => {
  const { nodes, state, submit } = await page(t);
  nodes['login-token'].value = TOKEN;
  await submit();
  assert.equal(nodes['login-message'].hidden, false);
  assert.equal(nodes['login-message'].textContent, 'Not accepted.');
  assert.equal(nodes['login-token'].value, '');
  assert.equal(state.focused, 'login-token');
  nodes['login-file'].files = [{ size: 1e9 }];
  await submit();
  assert.match(nodes['login-message'].textContent, /too large/);
  assert.equal(state.focused, 'login-file');
});

test('the button shows that sign-in is running', async t => {
  let answer;
  const { nodes, state, submit } = await page(t, { login: () => new Promise(resolve => { answer = resolve; }) });
  nodes['login-token'].value = TOKEN;
  const done = submit(); await new Promise(setImmediate);
  assert.deepEqual([nodes['login-submit'].disabled, nodes['login-submit'].textContent], [true, 'Signing in…']);
  answer({ ok: true }); await done;
  assert.equal(state.replaced, '/');
  assert.equal(state.focused, null);
  assert.deepEqual([nodes['login-submit'].disabled, nodes['login-submit'].textContent], [false, 'Sign in']);
});

test('an expired session is explained', async t => {
  const { nodes } = await page(t, { hash: '#expired' });
  assert.equal(nodes['login-message'].textContent, 'Your session ended. Sign in again.');
  assert.equal(nodes['login-message'].hidden, false);
});
