import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { html, page, TOKEN } from './support/login-page.mjs';

const css = readFileSync(new URL('../mobile.css', import.meta.url), 'utf8');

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

test('a sign-in that is never answered times out with a clear message', async t => {
  const timeout = new AbortController(); let limit;
  t.mock.method(AbortSignal, 'timeout', ms => { limit = ms; return timeout.signal; });
  const { nodes, state, submit } = await page(t, { login: ({ signal }) => new Promise((_resolve, reject) => {
    signal.addEventListener('abort', () => reject(signal.reason));
  }) });
  nodes['login-token'].value = TOKEN;
  const done = submit(); await new Promise(setImmediate);
  assert.equal(limit, 15000);
  assert.equal(nodes['login-submit'].disabled, true);
  timeout.abort(); await done;
  assert.equal(nodes['login-message'].textContent,
    'The Tessera web server or control plane did not answer in time. Check the network and try again.');
  assert.deepEqual([nodes['login-submit'].disabled, nodes['login-submit'].textContent], [false, 'Sign in']);
  assert.equal(state.focused, 'login-token');
});

test('a sign-in that cannot be sent does not blame one component', async t => {
  const { nodes, state, submit } = await page(t, { login: async () => { throw new TypeError('network'); } });
  nodes['login-token'].value = TOKEN;
  await submit();
  assert.equal(nodes['login-message'].textContent,
    'The Tessera web server or control plane is unavailable. Check the network and try again.');
  assert.equal(nodes['login-submit'].disabled, false);
  assert.equal(state.focused, 'login-token');
});

test('an unreadable gateway error is not reported as a failed credential', async t => {
  let answer;
  const { nodes, submit } = await page(t, { login: async () => answer });
  const attempt = async (body, status) => {
    answer = new Response(body, { status });
    nodes['login-token'].value = TOKEN;
    await submit();
    return nodes['login-message'].textContent;
  };
  for (const status of [502, 503, 504]) {
    assert.equal(await attempt('<h1>Bad gateway</h1>', status),
      `The Tessera web server or control plane is unavailable (${status}). Try again shortly.`);
  }
  assert.equal(await attempt('{"detail":"Control plane is unavailable."}', 502), 'Control plane is unavailable.');
  assert.equal(await attempt('oops', 500), 'Sign-in failed (500).');
});

test('a rate limit keeps the button disabled for Retry-After, at most two minutes', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const detail = 'Too many sign-in attempts. Wait a minute.';
  let retryAfter; let sent = 0;
  const { nodes, state, submit } = await page(t, { login: async () => {
    sent++;
    return new Response(JSON.stringify({ detail }), { status: 429, headers: { 'Retry-After': retryAfter } });
  } });
  for (const [header, seconds] of [['60', 60], ['86400', 120]]) {
    retryAfter = header;
    nodes['login-token'].value = TOKEN;
    await submit();
    const before = sent;
    assert.equal(nodes['login-message'].textContent, detail);
    assert.equal(state.focused, 'login-token');
    t.mock.timers.tick(seconds * 1000 - 1);
    assert.equal(nodes['login-submit'].disabled, true);
    await submit();
    assert.equal(sent, before, 'nothing is sent during the wait');
    assert.equal(nodes['login-message'].textContent, detail, 'the message is not repeated');
    t.mock.timers.tick(1);
    assert.equal(nodes['login-submit'].disabled, false);
    assert.equal(nodes['login-message'].textContent, 'You can try signing in again now.');
  }
});

test('a rate limit without a usable Retry-After allows another try at once', async t => {
  let headers = {};
  const { nodes, submit } = await page(t, { login: async () => new Response('busy', { status: 429, headers }) });
  for (headers of [{}, { 'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT' }]) {
    nodes['login-token'].value = TOKEN;
    await submit();
    assert.equal(nodes['login-message'].textContent, 'Too many sign-in attempts. Wait before trying again.');
    assert.equal(nodes['login-submit'].disabled, false);
  }
});
