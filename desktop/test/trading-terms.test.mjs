import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import contract from '../ipc-contract.cjs';
import * as terms from '../trading-terms.mjs';

const read = path => readFileSync(new URL(path, import.meta.url), 'utf8');
const refused = (status, code = null) => ({ ok: false, status, code, sent: true });

test('the module is pure, so a browser loads the same file', () => {
  const source = read('../trading-terms.mjs');
  assert.doesNotMatch(source, /^import\b|\bimport\(|\brequire\(/m);
  // An empty context has the language built-ins only: no DOM and no Node globals.
  const run = expression => vm.runInNewContext(`${source.replace(/^export /gm, '')}\n${expression}`, {});
  assert.equal(run("tradingFailureText({ ok: false, status: 404, code: null, sent: true })"), terms.TRADING_READINESS.not_installed.detail);
  assert.match(read('../package.json'), /node --check trading-terms\.mjs/);
});

const complete = (changes = {}) => ({ health: 'ok', issues: [], vendor_data: { config: 'configured', sources: [{ connector_id: 'trading.vendor', configured: true }] },
  posture: { plan: 'locked' }, kill_switch: { state: 'not_configured' }, ...changes });

test('the setup is ready only with market data and a locked plan, and says what is missing', () => {
  const state = (setup, key) => setup.items.find(item => item.key === key).state;
  const done = terms.tradingSetup(complete()); assert.equal(done.ready, true); assert.equal(done.dataOnly, false);
  assert.equal(state(done, 'kill_switch'), 'optional', 'a switch that is not reported blocks nothing');
  const bare = terms.tradingSetup(complete({ vendor_data: { config: 'not_configured', sources: [] }, posture: { plan: 'none' } }));
  assert.equal(bare.ready, false); assert.equal(bare.dataOnly, true); assert.match(bare.detail, /data-only mode.*Still needed: market data and a locked Trading plan\./);
  assert.deepEqual(['module', 'data', 'plan'].map(key => state(bare, key)), ['done', 'missing', 'missing']);
  for (const vendor of [undefined, null, { config: 'invalid' }, { config: 'other' }, { config: 'configured', sources: [] }, { config: 'configured', sources: [{ configured: false }] }]) {
    assert.equal(terms.tradingSetup(complete({ vendor_data: vendor })).ready, false, JSON.stringify(vendor));
  }
  for (const plan of ['none', 'no_trading_extension', 'unreadable', 'other', undefined]) assert.equal(terms.tradingSetup(complete({ posture: { plan } })).ready, false, plan);
  assert.match(terms.tradingSetup({}).detail, /^Not known: market data and a locked Trading plan\.$/, 'what is not reported is not called missing');
  for (const value of [undefined, null, [], {}]) assert.equal(terms.tradingSetup(value).ready, false);
  for (const item of [...bare.items, ...terms.tradingSetup({}).items].filter(item => ['missing', 'unknown'].includes(item.state))) assert.ok(item.next, item.key);
  assert.doesNotMatch(JSON.stringify([bare, Object.values(terms.DATA_SETUP)]), /operator|control plane|instance|not_configured/i);
});

test('issues are counted honestly and named in plain words', () => {
  const issue = (severity, code, subject = 'vendor_data') => ({ severity, code, subject });
  const count = (issues, health = 'ok') => { const { label, tone } = terms.tradingIssues({ issues, health }); return [label, tone]; };
  assert.deepEqual(count([]), ['None', 'neutral']); assert.deepEqual(count([], 'attention'), ['Needs attention', 'warn']);
  assert.deepEqual(count([issue('info', 'data_not_configured'), issue('info', 'plan_none'), issue('info', 'kill_switch_not_configured')]), ['3 notes', 'neutral']);
  assert.deepEqual(count([issue('warning', 'plugin_failed', 'x:y')]), ['1 warning', 'warn']); assert.deepEqual(count([issue('warning', 'a'), issue('info', 'b')]), ['1 warning, 1 note', 'warn']);
  assert.deepEqual(count([issue('severe', 'a')]), ['1 warning', 'warn'], 'an unknown severity is not played down');
  assert.deepEqual(terms.tradingIssues({ issues: [issue('info', 'data_not_configured'), issue('warning', 'custody_new', 'trading.vendor'), issue('info', '<b>')] }).lines,
    ['Note: Market data is not set up yet', 'Warning: Custody new (trading.vendor)', 'Note: Unrecognised issue']);
});

test('readiness follows the status and code of a Trading result', () => {
  for (const [result, state] of [
    [{ ok: true, value: {} }, 'setup'], [{ ok: true, value: null }, 'setup'], [{ ok: true, value: complete() }, 'ready'], [{ ok: true, value: complete({ posture: { plan: 'none' } }) }, 'setup'], [refused(409, 'trading_module_disabled'), 'disabled'], [refused(404), 'not_installed'],
    [refused(403, 'forbidden'), 'forbidden'], [refused(403), 'forbidden'], [refused(null), 'unreachable'], [refused(502), 'unreachable'], [refused(503), 'unreachable'],
    [refused(404, 'proposal_unknown'), 'unknown'], [refused(409, 'build_in_progress'), 'unknown'], [refused(500), 'unknown'],
    [undefined, 'unknown'], [null, 'unknown'], ['ready', 'unknown'], [{}, 'unknown']]) {
    assert.equal(terms.tradingReadiness(result), state, JSON.stringify(result));
  }
  assert.deepEqual(Object.keys(terms.TRADING_READINESS), ['ready', 'setup', 'disabled', 'not_installed', 'forbidden', 'unreachable', 'unknown']);
  assert.match(terms.TRADING_READINESS.not_installed.detail, /not installed on this instance/);
  assert.match(terms.TRADING_READINESS.disabled.detail, /installed but not enabled on this instance/);
  assert.match(terms.TRADING_READINESS.forbidden.detail, /does not have permission to read or decide Trading data/);
});

test('every refusal code the Trading data routes publish has its own words', () => {
  const root = '../../packages/tessera-trading';
  const published = [`${root}-securitymaster/src/tessera_trading_securitymaster/api.py`, `${root}-historicaldata/src/tessera_trading_historicaldata/status_surfaces.py`]
    .flatMap(path => [.../^CONFLICT_CODES[^{]*\{([\s\S]*?)^\}/m.exec(read(path))[1].matchAll(/^ {4}"([a-z_]+)":/gm)].map(match => match[1]));
  assert.ok(published.length > 25);
  for (const code of [...published, 'cursor_moved', 'cursor_unstable', 'live_execution_refused', 'mode_invalid', 'scenario_unknown', 'restore_hold_active',
    'digest_mismatch', 'stale_digest', 'invalid_state', 'not_found', 'forbidden', 'unauthorized', 'owner_route_denied']) {
    assert.ok(terms.TRADING_REFUSAL_CODES.includes(code), code);
    assert.doesNotMatch(terms.tradingRefusalText(code), new RegExp(`\\(${code}\\)`));
  }
});

test('an unlisted code is shown only when well formed', () => {
  assert.equal(terms.tradingRefusalText('new_code'), 'Trading refused the request (new_code).');
  for (const code of ['<b>x</b>', 'a'.repeat(65), 'A', '', null, undefined, {}, 'ok\n']) {
    assert.equal(terms.tradingRefusalText(code), 'Trading refused the request.');
  }
  for (const code of ['constructor', 'toString', '__proto__']) assert.doesNotMatch(terms.tradingRefusalText(code), /function|object/i);
});

test('a failed decision without a definite answer is never reported as refused', () => {
  assert.equal(terms.tradingFailureText({ ok: true, value: 1 }), null);
  assert.match(terms.tradingFailureText(refused(null), { command: true }), /outcome of this decision is unknown/);
  assert.match(terms.tradingFailureText(refused(500), { command: true }), /outcome of this decision is unknown/);
  assert.match(terms.tradingFailureText({ ...refused(503), sent: false }, { command: true }), /was not sent/);
  assert.match(terms.tradingFailureText(refused(409, 'restore_hold'), { command: true }), /held after a restore/);
  assert.match(terms.tradingFailureText(refused(null)), /did not answer/);
  assert.match(terms.tradingFailureText(refused(404)), /not installed/);
  assert.match(terms.tradingFailureText(undefined), /./);
});

test('the posture says research and paper only', () => {
  assert.deepEqual(terms.TRADING_POSTURE.badges.map(badge => badge.label), ['Research only', 'Paper only', 'No broker connection']);
  assert.match(terms.TRADING_POSTURE.summary, /research and paper simulation only.*no broker connection.*cannot place live orders/);
});

test('surfaces and decisions name real bridge methods, and labels cover the server states', () => {
  const connection = read('../connection.mjs');
  assert.equal(Object.keys(terms.TRADING_SURFACES).length, 11);
  for (const [method, surface] of Object.entries(terms.TRADING_SURFACES)) {
    assert.ok(contract.rendererMethods.includes(method), method);
    const body = connection.slice(connection.indexOf(`  ${method}(`)).split('\n  }')[0].split('\n').slice(0, 2).join('\n');
    assert.ok(body.includes(surface.route.replace('{season_id}', '')), method);
    assert.ok(surface.label && surface.description && terms.TRADING_EVIDENCE[surface.evidence], method);
  }
  assert.equal(Object.keys(terms.SECMASTER_DECISIONS).length, 5);
  for (const method of Object.keys(terms.SECMASTER_DECISIONS)) assert.ok(contract.rendererMethods.includes(method), method);
  for (const status of ['proposed', 'approved', 'succeeded', 'failed', 'rejected', 'withdrawn', 'outcome_unknown']) {
    assert.notEqual(terms.secmasterProposalStatus(status).label, 'Unrecognised state', status);
  }
  assert.equal(terms.secmasterProposalStatus('constructor').label, 'Unrecognised state');
  assert.equal(terms.secmasterProposalKind('policy'), 'Final-return policy');
  assert.equal(terms.secmasterProposalKind('x'), 'Unrecognised proposal');
  const tones = new Set([terms.TRADING_READINESS, terms.TRADING_EVIDENCE, terms.SECMASTER_DECISIONS].flatMap(Object.values).map(item => item.tone));
  for (const tone of tones) assert.ok(['neutral', 'good', 'warn', 'bad'].includes(tone));
});
