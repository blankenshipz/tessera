import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { ControlConnection } from '../../desktop/connection.mjs';
import { proxiedMethods } from '../bridge-methods.mjs';
import { INBOX_CALLS } from './support/inbox-calls.mjs';
import { TRADING_CALLS } from './support/trading-calls.mjs';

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
  tradingSeasonId: 'season-1', tradingProposalId: `smp_${'0'.repeat(32)}`, tradingItemId: `rv_${'0'.repeat(16)}`,
  tradingSecurityId: `sm_${'0'.repeat(16)}`, inboxItemId: 'campaign_approval%3Acamp_1',
};
// listProjectMcpCalls builds its optional filters from a list of [query key, value] pairs.
const callFilters = [...(/const filters = \[(\[.*\])\]$/m.exec(source)?.[1] ?? '').matchAll(/\['([a-z_]+)', \w+\]/g)].map(match => match[1]);
const plain = { status: 'pending', filters: callFilters.map(key => `&${key}=x`).join(''), planDigest: 'b'.repeat(64), after: '0', limit: '100', maxBytes: '4096', query: '?status=proposed' };
// The keys each query builder can return; an inline `tradingQuery({ key: ... })` names its own.
const queries = {
  tradingPage: ['offset', 'limit'], tradingPreviewQuery: ['scenario', 'offset', 'limit'],
  tradingFinalReturnQuery: ['as_of', 'policy_ref', 'plan_pin_digest'],
  inboxQuery: ['kind', 'include_snoozed', 'cursor', 'limit'], involvementQuery: ['campaign_id', 'agent'],
};
function tradingKeys(expression) {
  const builder = /^tradingQuery\((\w+)\(\w+\)\)$/.exec(expression);
  const keys = builder ? queries[builder[1]] : [...expression.matchAll(/[{,] ([a-z_]+): /g)].map(match => match[1]);
  if (!keys?.length) throw new Error(`Unhandled Trading query: ${expression}`);
  return `?${keys.map(key => `${key}=x`).join('&')}`;
}
function render(text) {
  let out = '';
  for (let at = 0; at < text.length; at++) {
    if (!text.startsWith('${', at)) { out += text[at]; continue; }
    let depth = 1; let end = at + 2;
    for (; depth; end++) { if (text[end] === '{') depth++; else if (text[end] === '}') depth--; }
    const expression = text.slice(at + 2, end - 1);
    const call = /^(\w+)\(/.exec(expression);
    const optional = /[?&]([a-z_]+)=/.exec(expression);
    if (call?.[1] === 'tradingQuery') out += tradingKeys(expression);
    else if (call && samples[call[1]]) out += samples[call[1]];
    else if (Object.hasOwn(plain, expression)) out += plain[expression];
    else if (expression.includes('?') && optional) out += `${optional[0]}x`;
    else throw new Error(`Unhandled path expression: ${expression}`);
    at = end - 1;
  }
  return out;
}

/** The rest of a call's arguments, from the end of its first one to the closing bracket. */
function remainingArguments(start) {
  let at = start;
  for (let depth = 1; ; at++) {
    if ('([{'.includes(source[at])) depth++;
    else if (')]}'.includes(source[at]) && --depth === 0) return source.slice(start, at);
  }
}

const routes = [];
let callSites = 0;
const SITES = /this\.#(request|put|delete|send|tradingRead|tradingDecide|trading|ownerRead|ownerDecide|serverRead|mcp)\(/g;
for (const match of source.matchAll(SITES)) {
  let at = match.index + match[0].length;
  if (match[1] === 'send') at = source.indexOf(',', at) + 2;
  if (!['`', "'"].includes(source[at])) continue; // The generic request helpers' own bodies.
  callSites++;
  const { text, end } = literal(at);
  const put = match[1] === 'put' || (match[1] === 'mcp' && remainingArguments(end).endsWith(", 'PUT'"));
  const method = put ? 'PUT' : match[1] === 'delete' ? 'DELETE' : ['tradingRead', 'ownerRead', 'serverRead'].includes(match[1]) ? 'GET' : ['tradingDecide', 'ownerDecide'].includes(match[1]) ? 'POST' : source[end] === ')' ? 'GET' : 'POST';
  routes.push({ method, target: render(text) });
}
const content = /const path = (?=`)/.exec(source);
routes.push({ method: 'GET', target: render(literal(content.index + content[0].length).text) });

const compiled = allowlist.routes.map(route => ({ ...route, pattern: new RegExp(`^${route.path.split('/')
  .map(part => part.startsWith('{') ? `(?:${allowlist.parameters[part.slice(1, -1)]})` : part).join('/')}$`) }));
const find = ({ method, target }) => compiled.find(route => route.method === method && route.pattern.test(target.split('?')[0]));
const desktopOnly = ({ target }) => target === '/credentials' || target.endsWith('/enrollment');

test('the extraction sees every request site', () => {
  // #request, #put, #delete and #trading each forward to #send once; the read, decide and server helpers
  // to #trading; and #mcp to #put or #request.
  const generic = 11;
  const total = [...source.matchAll(SITES)].length;
  assert.equal(callSites, total - generic);
  assert.ok(routes.length > 161);
  // Any other private request helper must be added to SITES.
  const helpers = [...source.matchAll(/^  (?:async )?#(\w+)\((?:connection, )?path\b/gm)].map(match => match[1]);
  assert.deepEqual(helpers.sort(), ['delete', 'mcp', 'ownerDecide', 'ownerRead', 'put', 'request', 'send', 'serverRead', 'trading', 'tradingDecide', 'tradingRead']);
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
  for (const method of ['GET', 'POST', 'PUT', 'DELETE']) assert.equal(find({ method, target: '/credentials' }), undefined);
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

test('every Trading read is allowed for GET only and every Trading decision for POST only', async () => {
  assert.deepEqual(TRADING_CALLS.map(([name]) => name).sort(), proxiedMethods.filter(name => name.startsWith('trading')).sort());
  const sent = [];
  const connection = new ControlConnection(async (url, { method, headers }) => {
    if (!url.endsWith('/me')) sent.push({ method, target: url.slice('https://control.test'.length), key: headers['Idempotency-Key'] });
    return new Response(JSON.stringify({ principal_id: 'owner', org_id: 'org' }));
  });
  await connection.connect({ id: 'one', name: 'one', endpoint: 'https://control.test', token: 'x'.repeat(43) });
  const used = new Set();
  for (const [name, args, method] of TRADING_CALLS) {
    sent.length = 0;
    assert.equal((await connection[name](...args)).ok, true, name);
    const [{ target, key, ...request }] = sent;
    assert.equal(request.method, method, name);
    assert.equal(key, method === 'POST' ? 'key-1' : undefined, name);
    const entry = find({ method, target });
    assert.ok(entry, `${method} ${target} is not allowlisted`);
    used.add(entry);
    // The samples pass every argument, so they name every query key.
    assert.deepEqual([...new URLSearchParams(target.split('?')[1] ?? '').keys()].sort(), [...entry.query].sort(), name);
    for (const other of ['GET', 'POST', 'PUT'].filter(value => value !== method)) {
      assert.equal(find({ method: other, target }), undefined, `${other} ${target} must be refused`);
    }
  }
  assert.ok(compiled.filter(route => route.path.startsWith('/trading/')).every(route => used.has(route)), 'no other Trading route');
  assert.equal(used.size, 36);
});

test('every inbox and involvement call is allowed with its own method and query keys only', async () => {
  assert.deepEqual([...new Set(INBOX_CALLS.map(([name]) => name))].sort(), proxiedMethods.filter(name => /inbox|involvement/i.test(name)).sort());
  const sent = [];
  const connection = new ControlConnection(async (url, { method }) => {
    if (!url.endsWith('/me')) sent.push({ method, target: url.slice('https://control.test'.length) });
    return new Response(JSON.stringify({ principal_id: 'owner', org_id: 'org' }));
  });
  await connection.connect({ id: 'one', name: 'one', endpoint: 'https://control.test', token: 'x'.repeat(43) });
  for (const [name, args, method] of INBOX_CALLS) {
    assert.equal((await connection[name](...args)).ok, true, name);
    const { target } = sent.at(-1); const entry = find({ method, target });
    assert.ok(entry, `${method} ${target} is not allowlisted`);
    assert.deepEqual([...new URLSearchParams(target.split('?')[1] ?? '').keys()].sort(), [...entry.query].sort(), name);
  }
  for (const target of ['/inbox/x', '/inbox/unknown/decide', '/inbox/a%3Ab%2Fc/decide']) assert.equal(find({ method: 'POST', target }), undefined, target);
});

test('agent memory and shared contexts are reachable as two lists for GET only', () => {
  const found = allowlist.routes.filter(route => /memory|context/.test(route.path) && route.path.startsWith('/projects/'));
  assert.deepEqual(found.map(route => `${route.method} ${route.path} ${route.query}`), ['GET /projects/{id}/agent-contexts limit,offset', 'GET /projects/{id}/memory-records limit,offset,pinned,status']);
  for (const method of ['POST', 'PUT', 'DELETE']) for (const path of ['memory-records', 'memory-records/mem_1', 'memory-records/mem_1/archive', 'agent-contexts']) assert.equal(find({ method, target: `/projects/p1/${path}` }), undefined);
  for (const target of ['/projects/p1/memory-records/mem_1', '/projects/p1/memory-records/mem_1/revisions', '/agent-contexts/ctx_1', '/projects/p1/agent-memory']) assert.equal(find({ method: 'GET', target }), undefined, target);
});

test('the MCP connector routes are the 21 the desktop uses, without the OAuth callback', () => {
  const mcp = compiled.filter(route => /\/(mcp-|agent-tool-approvals)/.test(route.path));
  assert.deepEqual(mcp.map(route => `${route.method} ${route.path}`).sort(), [
    'GET /mcp-connections', 'GET /mcp-connectors', 'GET /mcp-connectors/{id}', 'GET /mcp-connectors/{id}/snapshots',
    'GET /projects/{id}/agent-tool-approvals', 'GET /projects/{id}/mcp-calls', 'GET /projects/{id}/mcp-grants',
    'POST /mcp-connections', 'POST /mcp-connections/{id}/confirm', 'POST /mcp-connections/{id}/revoke', 'POST /mcp-connectors', 'POST /mcp-connectors/{id}/admit',
    'POST /mcp-connectors/{id}/oauth/start', 'POST /mcp-connectors/{id}/revoke',
    'POST /mcp-connectors/{id}/snapshots/{id}/review', 'POST /mcp-connectors/{id}/test',
    'POST /mcp-oauth-flows/{id}/confirm', 'POST /projects/{id}/agent-tool-approvals/{id}/decide',
    'POST /projects/{id}/mcp-grants', 'POST /projects/{id}/mcp-grants/{id}/revoke',
    'PUT /mcp-connectors/{id}/tool-policy',
  ]);
  for (const path of ['/mcp-connections', '/mcp-connections/{id}/confirm']) assert.deepEqual(mcp.find(route => route.method === 'POST' && route.path === path).query, []);
  for (const method of ['GET', 'PUT', 'DELETE']) assert.equal(find({ method, target: '/mcp-connections/link_1/confirm' }), undefined);
  assert.deepEqual([...callFilters].sort(), ['agent_id', 'connector_id', 'outcome', 'person_id']);
  // web_server.py answers the provider's redirect itself: a code does not fit the query rules.
  for (const method of ['GET', 'POST', 'PUT']) assert.equal(find({ method, target: '/mcp-oauth/callback' }), undefined);
});
