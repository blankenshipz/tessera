import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = readFileSync(new URL('../../desktop/connection.mjs', import.meta.url), 'utf8');
const allowlist = JSON.parse(readFileSync(new URL('../proxy-allowlist.json', import.meta.url), 'utf8'));

/** Read the string or template literal that starts at `start`, honouring nested `${...}`. */
function literal(start) {
  const quote = source[start]; let at = start + 1; let depth = 0;
  for (; depth || source[at] !== quote; at++) {
    if (source.startsWith('${', at)) { depth++; at++; } else if (depth && source[at] === '{') depth++;
    else if (depth && source[at] === '}') depth--;
  }
  return { text: source.slice(start + 1, at), end: at + 1 };
}

// A sample value for each validator, and the query each optional suffix can add. An unknown
// expression throws, so a new route shape in connection.mjs must be considered here.
const samples = {
  resourceId: 'project_1-a', moduleResourceId: 'tessera.trading', moduleProposalId: `modprop_${'0'.repeat(32)}`,
  experimentDefinitionId: `rexp_${'0'.repeat(32)}`, experimentVersionId: `rexver_${'0'.repeat(32)}`,
  operationId: 'a'.repeat(32), waveLabel: 'wave.1', agentName: 'scout-1', agentRunId: 'run.1%3A2',
  pageQuery: 'offset=0&limit=100', interactionPageQuery: 'offset=0&limit=100',
};
const plain = { planDigest: 'b'.repeat(64), after: '0', limit: '100', maxBytes: '4096', query: '?status=proposed' };
function render(text) {
  let out = '';
  for (let at = 0; at < text.length; at++) {
    if (!text.startsWith('${', at)) { out += text[at]; continue; }
    let depth = 1; let end = at + 2;
    for (; depth; end++) { if (text[end] === '{') depth++; else if (text[end] === '}') depth--; }
    const expression = text.slice(at + 2, end - 1);
    const call = /^(\w+)\(/.exec(expression);
    const optional = /[?&]([a-z_]+)=/.exec(expression);
    if (call && samples[call[1]]) out += samples[call[1]];
    else if (Object.hasOwn(plain, expression)) out += plain[expression];
    else if (expression.includes('?') && optional) out += `${optional[0]}x`;
    else throw new Error(`Unhandled path expression: ${expression}`);
    at = end - 1;
  }
  return out;
}

const routes = [];
let callSites = 0;
for (const match of source.matchAll(/this\.#(request|put|send)\(/g)) {
  let at = match.index + match[0].length;
  if (match[1] === 'send') at = source.indexOf(',', at) + 2;
  if (!['`', "'"].includes(source[at])) continue; // The generic #request/#put bodies.
  callSites++;
  const { text, end } = literal(at);
  const method = match[1] === 'put' ? 'PUT' : source[end] === ')' ? 'GET' : 'POST';
  routes.push({ method, target: render(text) });
}
const content = /const path = (?=`)/.exec(source);
routes.push({ method: 'GET', target: render(literal(content.index + content[0].length).text) });

const compiled = allowlist.routes.map(route => ({ ...route, pattern: new RegExp(`^${route.path.split('/')
  .map(part => part.startsWith('{') ? `(?:${allowlist.parameters[part.slice(1, -1)]})` : part).join('/')}$`) }));
const find = ({ method, target }) => compiled.find(route => route.method === method && route.pattern.test(target.split('?')[0]));
const desktopOnly = ({ target }) => target === '/credentials' || target.endsWith('/enrollment');

test('the extraction sees every request site', () => {
  const generic = 3; // #request and #put each forward to #send once; #send(candidate) is counted.
  const total = [...source.matchAll(/this\.#(request|put|send)\(/g)].length;
  assert.equal(callSites, total - (generic - 1));
  assert.ok(routes.length > 115);
});

test('every desktop route and query key is allowlisted, except the desktop-only ones', () => {
  for (const route of routes.filter(item => !desktopOnly(item))) {
    const entry = find(route);
    assert.ok(entry, `${route.method} ${route.target} is not allowlisted`);
    for (const key of new URLSearchParams(route.target.split('?')[1] ?? '').keys()) {
      assert.ok(entry.query.includes(key), `${route.method} ${route.target} needs ${key}`);
    }
  }
});

test('credential issuance and protected enrollment are not reachable', () => {
  const refused = routes.filter(desktopOnly);
  assert.deepEqual(refused.map(route => route.method).sort(), ['GET', 'POST']);
  for (const route of refused) assert.equal(find(route), undefined);
  for (const method of ['GET', 'POST', 'PUT']) assert.equal(find({ method, target: '/credentials' }), undefined);
  assert.ok(!/credential|enrollment/.test(allowlist.routes.map(route => route.path).join('\n')));
});

test('the allowlist holds no route or query key the desktop does not use', () => {
  for (const entry of compiled) {
    const users = routes.filter(route => find(route) === entry);
    assert.ok(users.length, `${entry.method} ${entry.path} is unused`);
    const keys = new Set(users.flatMap(route => [...new URLSearchParams(route.target.split('?')[1] ?? '').keys()]));
    assert.deepEqual([...entry.query].sort(), [...keys].sort(), entry.path);
  }
});
