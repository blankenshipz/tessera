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

test('readiness follows the status and code of a Trading result', () => {
  for (const [result, state] of [
    [{ ok: true, value: {} }, 'ready'], [refused(409, 'trading_module_disabled'), 'disabled'], [refused(404), 'not_installed'],
    [refused(403, 'forbidden'), 'forbidden'], [refused(403), 'forbidden'], [refused(null), 'unreachable'], [refused(502), 'unreachable'], [refused(503), 'unreachable'],
    [refused(404, 'proposal_unknown'), 'unknown'], [refused(409, 'build_in_progress'), 'unknown'], [refused(500), 'unknown'],
    [undefined, 'unknown'], [null, 'unknown'], ['ready', 'unknown'], [{}, 'unknown']]) {
    assert.equal(terms.tradingReadiness(result), state, JSON.stringify(result));
  }
  assert.deepEqual(Object.keys(terms.TRADING_READINESS), ['ready', 'disabled', 'not_installed', 'forbidden', 'unreachable', 'unknown']);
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
