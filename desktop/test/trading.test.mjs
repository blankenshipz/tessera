import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { ControlConnection } from '../connection.mjs';
import { createTradingView, fieldLabel, fieldValue, flatFields, localPage, PREVIEW_SCENARIOS, resolutionValues } from '../trading.mjs';
import { TRADING_SURFACES } from '../trading-terms.mjs';
import { all, allText, buttonIn, settle, viewFixture } from './view-fixture.mjs';

const DIGEST = 'a'.repeat(64);
const ID = `smp_${'1'.repeat(32)}`;
const ITEM = `rv_${'2'.repeat(16)}`;
const SECURITY = `sm_${'3'.repeat(16)}`;
const ok = value => ({ ok: true, value });
const refusal = (status, code = null, sent = true) => ({ ok: false, status, code, sent });
const summary = (changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2026-01-02T03:04:05Z', health: 'attention',
  issues: [{ severity: 'warning', code: 'archive_missing', subject: 'trading.vendor' }],
  packages: [{ name: 'tessera-trading-events', state: 'installed', version: '0.1.0' }, { name: 'tessera-trading-marketmodel', state: 'not_installed', version: null }],
  plugins: [], vendor_data: { config: 'configured', contents_read: false, sources: [{ connector_id: 'trading.vendor', configured: true, custody_tier: 'licensed', problem: null, freshness: { state: 'ok', newest_manifest_at: '2026-01-01T00:00:00Z', age_days: 1.13 } }] },
  posture: { execution: 'paper_only', plan: 'locked' }, kill_switch: { state: 'not_configured', source: null, detail: 'Check one with `tessera trading summary --operator-config PATH`.' }, ...changes });
const bare = () => summary({ health: 'ok', vendor_data: { config: 'not_configured', sources: [{ connector_id: 'trading.vendor', configured: false, freshness: { state: 'not_configured' } }] }, posture: { execution: 'paper_only', plan: 'none' },
  issues: [['data_not_configured', 'vendor_data'], ['plan_none', 'posture'], ['kill_switch_not_configured', 'kill_switch']].map(([code, subject]) => ({ severity: 'info', code, subject })) });
/** What is read without opening the complete record. */
const plainText = node => (node.tagName === 'details' && node.children[0]?.textContent === 'Complete record' ? '' : [node.textContent, ...node.children.map(plainText)].join(' '));
const page = (offset = 0, total = 60, limit = 25) => ({ total, limit, offset, next_offset: offset + limit < total ? offset + limit : null });
const study = (items, changes = {}) => ({ state: 'ok', package: 'tessera-trading-stress', missing_package: null, note: 'Fixed input.', report: { verdict: 'not_run' }, items, page: page(0, items.length), ...changes });
const preview = (scenario, offset) => ({ ...study([{ symbol: 'SYN00', decision: 'entry', target_weight: 0.0512345678 }]), scenarios: Object.keys(PREVIEW_SCENARIOS), page: page(offset),
  report: { scenario, summary: `About ${scenario}.`, orders_placed: 0, risk: { gross: 0.9 }, turnover_cost: { total_cost: 0.001 }, constraints: [],
    readiness: { ready: false, reason: 'A synthetic preview can never enter a season.', checks: [{ check: 'plan', status: 'not_run', detail: 'x' }] } } });
const proposal = (changes = {}) => ({ id: ID, kind: 'build', status: 'proposed', digest: DIGEST, body: { vendor: { collection: 'daily' } }, proposed_by: 'agent-1', proposed_at: '2026-01-01T00:00:00Z', rationale: null, ...changes });
const data = (changes = {}) => ({ tradingSummary: async () => ok(summary()), tradingSecmasterStatus: async () => ok({ pending_proposals: 1, coverage: { securities: 12 } }),
  tradingSecmasterAudit: async () => ok({ securities: 12, by_year: { 2020: { delistings: 3 } } }), tradingSecmasterPolicies: async () => ok({ builtin: [], approved: [], proposed: [], current_ref: null, default_ref: 'base@x' }),
  tradingSecmasterReview: async () => ok({ items: [{ item_id: ITEM, security_id: SECURITY, symbol: 'ABC', kind: 'merger', date: '2020-01-02', notes: ['terms_missing'] }] }),
  tradingSecmasterProposals: async () => ok({ proposals: [proposal()] }), tradingSecmasterProposal: async () => ok(proposal()), ...changes });
const select = async (ui, id, value) => { ui.$(id).value = value; ui.$(id).listeners.change(); await settle(); };
const open = async (api, identity) => { const ui = viewFixture(createTradingView, api, identity); await ui.view.load(); return ui; };
const openTab = (ui, name) => ui.click(ui.$(`trading-tab-${name}`));
const openData = async (ui, name) => { await openTab(ui, 'data'); if (name !== 'status') await ui.click(ui.$(`trading-data-${name}`)); };
const openBuild = async ui => { await openData(ui, 'proposals'); await ui.click(buttonIn(ui.$('trading-proposals'), 'Open proposal')); };
const confirm = async ui => { ui.$('trading-decision-confirm').checked = true; await ui.submit('trading-decision-form'); };

test('labels, values and local pages are plain and bounded', () => {
  assert.equal(fieldLabel('max_drawdown'), 'Max drawdown'); assert.equal(fieldLabel('trading.vendor'), 'trading.vendor');
  assert.equal(fieldValue(0.0512345678), '0.0512346'); assert.equal(fieldValue(false), 'no'); assert.equal(fieldValue([]), 'none'); assert.equal(fieldValue(null), 'not recorded');
  assert.deepEqual(flatFields({ a: { b_c: 1 }, d: {} }), [['A · b c', '1'], ['D', '{}']]);
  assert.deepEqual(localPage([1, 2, 3], 2, 2), { rows: [3], page: { total: 3, limit: 2, offset: 2, next_offset: null } });
});

test('the overview shows readiness, posture, packages and freshness', async () => {
  const ui = await open({ tradingSummary: async () => ok(summary()) });
  assert.match(allText(ui.$('trading-readiness')), /Ready/); assert.equal(ui.$('trading-readiness').dataset.tone, 'good');
  assert.match(allText(ui.$('trading-posture')), /Research only.*Paper only.*No broker connection/);
  assert.match(ui.$('trading-posture-summary').textContent, /cannot place live orders/);
  const text = allText(ui.$('trading-summary'));
  assert.match(text, /Kill switch.*Not reported here.*no broker connection and there are no live orders/);
  assert.match(text, /1 of 2 Trading packages.*Filing events.*0\.1\.0/); assert.match(text, /Not installed: Market model/);
  assert.match(text, /trading\.vendor Ok 2026-01-01T00:00:00Z 1\.13/); assert.match(text, /1 warning.*Warning: The archive folder does not exist \(trading\.vendor\)/); assert.doesNotMatch(text, /No warnings/);
  assert.match(text, /Running as Paper research with a locked plan/); assert.doesNotMatch(plainText(ui.$('trading-summary')), /tessera trading|operator/i);
  assert.equal(ui.calls.length, 1, 'only the summary is read, and nothing polls');
  await ui.click(ui.$('trading-overview-refresh')); assert.equal(ui.named('tradingSummary').length, 2);
  assert.deepEqual(ui.state.errors, []);
});

test('data-only mode without market data is a setup to finish, not ready', async () => {
  const ui = await open({ tradingSummary: async () => ok(bare()) }); const text = plainText(ui.$('trading-summary'));
  assert.match(allText(ui.$('trading-readiness')), /Setup needed.*data-only mode.*Still needed: market data and a locked Trading plan/); assert.notEqual(ui.$('trading-readiness').dataset.tone, 'good');
  assert.match(text, /Trading setup.*Done.*Trading module: Enabled.*To do.*Market data: Not set up yet.*docs\/research-data\.md.*To do.*Trading plan: None \(data-only mode\).*Optional.*Kill switch/s);
  assert.match(text, /Open issues 3 notes/); assert.match(text, /Running as Data only, without a Trading plan/); assert.match(text, /no vendor data to show/);
  assert.doesNotMatch(text, /No warnings|\bReady\b|operator|tessera trading|Mode Paper/);
  assert.equal(ui.$('trading-tabs').hidden, false, 'the synthetic views still work');
});

test('the package list comes after vendor data, closed on a narrow screen, and a refresh keeps it as it was', async () => {
  const packages = ui => all(ui.$('trading-summary'), node => node.tagName === 'details' && /^Installed packages \(1 of 2\)$/.test(node.children[0].textContent))[0];
  const wide = await open({ tradingSummary: async () => ok(summary()) }); assert.equal(packages(wide).open, true);
  assert.match(allText(wide.$('trading-summary')), /Vendor data freshness.*Installed packages/s);
  const queries = []; globalThis.matchMedia = query => { queries.push(query); return { matches: true }; };
  try {
    const ui = await open({ tradingSummary: async () => ok(summary()) }); assert.equal(packages(ui).open, false);
    packages(ui).open = true; await ui.view.load(); assert.equal(packages(ui).open, true);
    assert.deepEqual([...new Set(queries)], ['(max-width: 900px), (max-width: 1000px) and (max-height: 500px)'], 'the narrow query of the Remote Web shell');
  } finally { delete globalThis.matchMedia; }
});

test('without market data, one explanation replaces every data view and nothing is read in vain', async () => {
  let value = bare(); const ui = await open(data({ tradingSummary: async () => ok(value) })); await openTab(ui, 'data'); const region = ui.$('trading-data-setup');
  assert.equal(ui.calls.length, 1); assert.equal(region.hidden, false); assert.equal(ui.$('trading-data-views').hidden, true);
  for (const name of ['status', 'proposals', 'lookup', 'archive']) assert.equal(ui.$(`trading-data-panel-${name}`).hidden, true, name);
  assert.match(allText(region), /Market data is not set up yet.*set up on the server by its owner/s); assert.doesNotMatch(allText(region), /operator/i);
  assert.equal(all(region, node => node.attributes.role === 'status').length, 1);
  await ui.click(buttonIn(region, 'Check again')); assert.equal(ui.calls.length, 2); assert.equal(region.hidden, false);
  value = summary(); await ui.click(buttonIn(region, 'Check again'));
  assert.equal(region.hidden, true); assert.equal(ui.$('trading-data-panel-status').hidden, false); assert.match(allText(ui.$('trading-data-status-result')), /Pending proposals 1/);
});

test('refusals for missing market data are said once, even when the summary did not foresee them', async () => {
  const no = async () => refusal(409, 'data_not_configured');
  for (const [view, start] of [['status', null], ['proposals', null], ['archive', 'trading-archive-check']]) {
    const ui = await open(data({ tradingSecmasterStatus: no, tradingSecmasterAudit: no, tradingSecmasterPolicies: no, tradingSecmasterReview: no, tradingSecmasterProposals: no, tradingArchiveStatus: no }));
    if (view === 'archive') await ui.click(ui.$('trading-data-archive')); // Chosen first, so that no other view is read.
    await openData(ui, view); if (start) await ui.click(ui.$(start));
    assert.equal(ui.$('trading-data-setup').hidden, false, view); assert.equal(ui.$(`trading-data-panel-${view}`).hidden, true, view);
    for (const id of ['trading-data-status-result', 'trading-audit', 'trading-policies', 'trading-review', 'trading-proposals', 'trading-archive']) assert.equal(allText(ui.$(id)).trim(), '', id);
    ui.view.clear(); assert.equal(ui.$('trading-data-setup').hidden, true); assert.deepEqual(ui.state.errors, []);
  }
});

for (const [name, result, label] of [['disabled', refusal(409, 'trading_module_disabled'), /Not enabled/], ['not installed', refusal(404), /Not installed/], ['forbidden', refusal(403, 'forbidden'), /No permission/]]) {
  test(`a module that is ${name} is a state, not an error`, async () => {
    const ui = await open({ tradingSummary: async () => result });
    assert.match(allText(ui.$('trading-readiness')), label); assert.deepEqual(ui.state.errors, []);
    assert.equal(ui.$('trading-tabs').hidden, true); assert.equal(ui.$('trading-panel-overview').hidden, false);
    assert.equal(ui.$('trading-summary').children.length, 0); assert.equal(ui.calls.length, 1);
  });
}

test('a real 403 leaves the desktop connected, and a real 401 does not', async () => {
  let status = 403;
  const connection = new ControlConnection(async url => (new URL(url).pathname === '/me' ?
    Response.json({ principal_id: 'p', org_id: 'o', role: 'human' }) : Response.json({ detail: 'x', code: status === 403 ? 'forbidden' : 'unauthorized' }, { status })));
  await connection.connect({ id: 'one', name: 'x', endpoint: 'http://127.0.0.1:8765', token: 'x'.repeat(43) });
  const ui = viewFixture(createTradingView, { tradingSummary: () => connection.tradingSummary() });
  await ui.view.load();
  assert.match(allText(ui.$('trading-readiness')), /No permission/); assert.ok(connection.status());
  status = 401; await assert.rejects(ui.view.load(), /session has expired/); assert.equal(connection.status(), null);
});

test('an unreachable control plane keeps the last overview, and a malformed one is not shown as ready', async () => {
  let result = ok(summary()); const ui = await open({ tradingSummary: async () => result });
  result = refusal(null); await ui.view.load();
  assert.match(allText(ui.$('trading-readiness')), /Unreachable/); assert.match(allText(ui.$('trading-summary')), /Filing events/);
  assert.match(ui.$('trading-overview-status').textContent, /may be stale/); assert.equal(ui.$('trading-tabs').hidden, false);
  result = ok(null); await ui.view.load(); assert.match(allText(ui.$('trading-readiness')), /Not known/);
});

test('the scenarios are exactly the ones the preview package defines', () => {
  const source = readFileSync(new URL('../../packages/tessera-trading/src/tessera_trading/preview.py', import.meta.url), 'utf8');
  const block = /^SCENARIOS = \{\n([\s\S]*?)^\}/m.exec(source)[1];
  assert.deepEqual(Object.keys(PREVIEW_SCENARIOS), [...block.matchAll(/^ {4}"([a-z_]+)": Scenario/gm)].map(match => match[1]));
});

test('the preview pages, switches scenario from the first page and shows a refusal in place', async () => {
  const ui = await open({ tradingSummary: async () => ok(summary()), tradingPreview: async (_id, query) => (query.scenario === 'high_cost' ? refusal(409, 'scenario_unknown') : ok(preview(query.scenario, query.offset))) });
  await openTab(ui, 'preview'); const region = ui.$('trading-preview-result');
  assert.deepEqual(ui.named('tradingPreview')[0][2], { scenario: 'baseline', offset: 0, limit: 25 });
  assert.match(allText(region), /About baseline\..*Orders placed 0.*SYN00 entry 0\.0512346.*Showing 1–25 of 60/s);
  assert.equal(buttonIn(region, 'Previous page').disabled, true);
  await ui.click(buttonIn(region, 'Next page')); assert.equal(ui.named('tradingPreview')[1][2].offset, 25);
  assert.match(allText(region), /Showing 26–50 of 60/);
  await select(ui, 'trading-scenario', 'tight_limits');
  assert.deepEqual(ui.named('tradingPreview')[2][2], { scenario: 'tight_limits', offset: 0, limit: 25 }); assert.match(allText(region), /Tight limits scenario/);
  await select(ui, 'trading-scenario', 'high_cost');
  assert.match(allText(region), /does not exist on this instance/); assert.doesNotMatch(allText(region), /Tight limits scenario/);
  assert.deepEqual(ui.state.errors, []);
});

test('a slow answer for one scenario never replaces a newer one', async () => {
  const waiting = {}; const ui = await open({ tradingSummary: async () => ok(summary()), tradingPreview: (_id, query) => new Promise(resolve => { waiting[query.scenario] = () => resolve(ok(preview(query.scenario, 0))); }) });
  await openTab(ui, 'preview'); await select(ui, 'trading-scenario', 'price_shock');
  waiting.price_shock(); await settle(); waiting.baseline(); await settle();
  assert.match(allText(ui.$('trading-preview-result')), /About price_shock/);
});

test('each inspection view loads alone, and one refusal hides no other', async () => {
  const methods = Object.keys(TRADING_SURFACES).filter(name => name.startsWith('tradingInspect'));
  assert.equal(methods.length, 9);
  const api = Object.fromEntries(methods.map(name => [name, async () => ok(study([{ name: `${name} row` }]))]));
  api.tradingInspectStress = async () => refusal(404); api.tradingInspectParity = async () => refusal(null);
  api.tradingInspectEvaluation = async () => ok(study([], { state: 'not_installed', missing_package: 'tessera-trading-evaluation', report: null }));
  api.tradingInspectTournamentSeasons = async () => ok(study([{ season_id: 'spring', state: 'ok' }]));
  api.tradingInspectTournamentRankings = async () => ok(study([{ rank: 1, contestant_id: 'c1' }]));
  const ui = await open({ tradingSummary: async () => ok(summary()), ...api }); await openTab(ui, 'inspection'); const region = ui.$('trading-surfaces');
  assert.equal(ui.calls.length, 1, 'opening the tab computes nothing');
  for (const name of methods) assert.match(allText(region), new RegExp(TRADING_SURFACES[name].label));
  await ui.click(buttonIn(region, 'Load Timing IC')); assert.deepEqual(ui.calls.slice(1), [['tradingInspectDiagnosticsTimingIc', 'one', { offset: 0, limit: 25 }]]);
  await ui.click(ui.$('trading-surfaces-all')); const text = allText(region);
  assert.match(text, /package that serves this view is not installed/); assert.match(text, /did not answer/); assert.match(text, /The package tessera-trading-evaluation is not installed/);
  assert.match(text, /tradingInspectShiftbench row/); assert.match(text, /tradingInspectDiagnosticsPrereg row/);
  assert.equal(ui.named('tradingInspectTournamentRankings').length, 0);
  await ui.click(buttonIn(region, 'Show rankings: spring'));
  assert.deepEqual(ui.named('tradingInspectTournamentRankings')[0].slice(2), ['spring', { offset: 0, limit: 25 }]); assert.match(allText(region), /Season spring.*c1/s);
  assert.deepEqual(ui.state.errors, []);
  for (const button of all(region, node => node.tagName === 'button')) assert.doesNotMatch(button.textContent, /order|execute|buy|sell/i);
});

test('the data status reads stand alone, and the archive is read only when asked', async () => {
  const ui = await open(data({ tradingSecmasterAudit: async () => refusal(409, 'plan_seal_unreadable'), tradingArchiveStatus: async () => ok({ state: 'mismatch', counts: { ok: 3, missing: 1 } }) }));
  await openData(ui, 'status');
  assert.match(allText(ui.$('trading-data-status-result')), /Pending proposals 1/); assert.match(allText(ui.$('trading-audit')), /sealed windows cannot be read/); assert.match(allText(ui.$('trading-review')), /Merger · ABC/);
  await ui.click(ui.$('trading-data-archive')); await ui.view.load(); assert.equal(ui.named('tradingArchiveStatus').length, 0);
  await ui.click(ui.$('trading-archive-check')); assert.equal(ui.named('tradingArchiveStatus').length, 1);
  assert.match(allText(ui.$('trading-archive')), /Mismatch found.*Counts · missing 1/s); assert.deepEqual(ui.state.errors, []);
});

test('proposals filter by kind and open their detail', async () => {
  const ui = await open(data()); await openData(ui, 'proposals');
  assert.deepEqual(ui.named('tradingSecmasterProposals')[0].slice(2), [null]);
  await select(ui, 'trading-proposal-kind', 'policy'); assert.deepEqual(ui.named('tradingSecmasterProposals')[1].slice(2), ['policy']);
  await ui.click(buttonIn(ui.$('trading-proposals'), 'Open proposal')); const detail = ui.$('trading-proposal');
  assert.match(allText(detail), new RegExp(`Waiting for the owner.*${DIGEST}.*collection`, 's'));
  assert.ok(buttonIn(detail, 'Run build')); assert.ok(buttonIn(detail, 'Reject')); assert.equal(buttonIn(detail, 'Approve policy'), undefined);
});

test('a proposal is offered for decision only while pending, to a person, with a digest', async () => {
  const actions = async (changes, identity) => { const ui = await open(data({ tradingSecmasterProposal: async () => ok(proposal(changes)) }), identity); await openBuild(ui); return ui; };
  assert.ok(buttonIn((await actions({ kind: 'policy' })).$('trading-proposal'), 'Approve policy')); assert.ok(buttonIn((await actions({ kind: 'resolution' })).$('trading-proposal'), 'Approve resolution'));
  for (const [changes, identity, text] of [[{ digest: 'short' }, undefined, /no usable digest/], [{}, { role: 'agent', kind: 'agent' }, /Only the instance owner/],
    [{ status: 'outcome_unknown', reconciliation: { changed_logs: [] } }, undefined, /Read the reconciliation/], [{ status: 'approved' }, undefined, /Approved/]]) {
    const ui = await actions(changes, identity); assert.match(allText(ui.$('trading-proposal')), text); assert.equal(buttonIn(ui.$('trading-proposal'), 'Reject'), undefined);
  }
  const ui = await actions({ id: `smp_${'9'.repeat(32)}` }); assert.match(allText(ui.$('trading-proposal')), /returned a different proposal/);
});

test('a decision needs confirmation, is bound to the digest on screen and carries a command identifier', async () => {
  const ui = await open(data({ tradingRunBuild: async () => ok({ status: 'failed' }) })); await openBuild(ui);
  await ui.click(buttonIn(ui.$('trading-proposal'), 'Run build'));
  assert.equal(ui.$('trading-decision-dialog').open, true); assert.match(ui.$('trading-decision-confirm-text').textContent, new RegExp(DIGEST)); assert.match(ui.$('trading-decision-effect').textContent, /Remote Web about 15 seconds/);
  await ui.submit('trading-decision-form'); assert.match(ui.state.errors.at(-1), /Confirm/); assert.equal(ui.named('tradingRunBuild').length, 0);
  ui.$('trading-decision-rationale').value = ' Checked. '; await confirm(ui);
  assert.deepEqual(ui.named('tradingRunBuild'), [['tradingRunBuild', 'one', ID, { expected_digest: DIGEST, rationale: 'Checked.' }, 'key']]);
  assert.equal(ui.$('trading-decision-dialog').open, false); assert.match(ui.state.notices.at(-1), /ended with status “failed”/, 'a failed build is not reported as a success');
  assert.equal(ui.named('tradingSecmasterProposal').length, 2, 'the record is read again');
});

test('refused and unanswered decisions are explained and leave the dialog and the record in place', async () => {
  let result; const ui = await open(data({ tradingRejectProposal: async () => result })); await openBuild(ui);
  await ui.click(buttonIn(ui.$('trading-proposal'), 'Reject'));
  for (const [reply, text] of [[refusal(409, 'restore_hold_active'), /held after a restore/], [refusal(409, 'restore_hold'), /held after a restore/], [refusal(409, 'build_in_progress'), /already running/],
    [refusal(409, 'digest_mismatch'), /does not match/], [refusal(409, 'stale_digest'), /changed after it was shown/], [refusal(409, 'idempotency_conflict'), /already used/],
    [refusal(409, 'trading_module_disabled'), /not enabled/], [refusal(403, 'owner_route_denied'), /Only the instance owner/], [refusal(null), /outcome of this decision is unknown/]]) {
    result = reply; await confirm(ui);
    assert.match(ui.state.errors.at(-1), text); assert.equal(ui.$('trading-decision-dialog').open, true); assert.match(allText(ui.$('trading-proposal')), /Waiting for the owner/);
  }
  assert.deepEqual(ui.state.notices, []);
});

test('a review item is resolved with typed values and a required rationale', async () => {
  assert.throws(() => resolutionValues({ reason: '' }), /at least one/); assert.throws(() => resolutionValues({ exchange_ratio: '0' }), /above 0/); assert.throws(() => resolutionValues({ cash_per_share: 'x' }), /number/);
  assert.deepEqual(resolutionValues({ reason: 'acquired', cash_per_share: '0', accepted: 'false' }), { reason: 'acquired', cash_per_share: 0, accepted: false });
  const ui = await open(data({ tradingResolveReviewItem: async () => ok({}) })); await openData(ui, 'status');
  await ui.click(buttonIn(ui.$('trading-review'), 'Resolve item')); assert.equal(ui.$('trading-resolution-fields').hidden, false);
  ui.$('trading-resolution-cash-per-share').value = '12.5';
  await confirm(ui); assert.match(ui.state.errors.at(-1), /rationale/);
  ui.$('trading-decision-rationale').value = 'Read the filing.'; await confirm(ui);
  assert.deepEqual(ui.named('tradingResolveReviewItem')[0].slice(2), [ITEM, { values: { cash_per_share: 12.5 }, rationale: 'Read the filing.' }, 'key']);
  assert.equal(ui.named('tradingSecmasterReview').length, 2);
});

test('a review item is offered for resolution only on the current queue, not on an earlier one', async () => {
  const items = Array.from({ length: 30 }, (_, index) => ({ item_id: `rv_${String(index).padStart(16, '0')}`, security_id: SECURITY, symbol: 'ABC', kind: 'merger', date: '2020-01-02', notes: [] }));
  const ui = await open(data({ tradingSecmasterReview: async () => ok({ items }) })); await openData(ui, 'status'); const region = ui.$('trading-review');
  assert.ok(buttonIn(region, 'Resolve item')); assert.doesNotMatch(allText(region), /queue as known at/);
  const asOf = '2025-01-02T03:04:05Z'; ui.$('trading-status-as-of').value = asOf; await ui.submit('trading-status-form');
  assert.deepEqual(ui.named('tradingSecmasterReview').at(-1).slice(2), [asOf]);
  const historical = () => { assert.match(allText(region), /Merger · ABC/); assert.equal(buttonIn(region, 'Resolve item'), undefined); assert.match(allText(region), /queue as known at 2025-01-02T03:04:05Z.*clear the time and refresh/s); };
  historical();
  // The page that is shown decides, not the field: an edited but unsent time changes nothing.
  ui.$('trading-status-as-of').value = ''; await ui.click(buttonIn(region, 'Next page')); historical();
  await ui.submit('trading-status-form'); assert.deepEqual(ui.named('tradingSecmasterReview').at(-1).slice(2), [null]);
  assert.ok(buttonIn(region, 'Resolve item')); assert.doesNotMatch(allText(region), /queue as known at/); assert.deepEqual(ui.state.errors, []);
});

test('decisions are fenced while the workspace is held or offline', async () => {
  const ui = await open(data()); await openBuild(ui); const button = buttonIn(ui.$('trading-proposal'), 'Reject');
  ui.state.mutable = false; ui.view.availability(); assert.equal(button.disabled, true); assert.equal(ui.$('trading-decision-submit').disabled, true);
  ui.state.mutable = true; ui.view.availability(); assert.equal(button.disabled, false);
});

test('lookups send exact arguments, and a match opens its security', async () => {
  const ui = await open(data({ tradingSecmasterResolve: async () => ok({ ticker: 'ABC', on: '2020-01-02', matches: [{ security_id: SECURITY, name: 'Abc' }], ambiguous: false }),
    tradingSecmasterUniverse: async () => ok({ on: '2020-01-02', securities: Array.from({ length: 30 }, (_, index) => ({ ticker: `T${index}` })) }),
    tradingSecmasterSecurity: async () => ok({ security_id: SECURITY, name: 'Abc', events: [] }), tradingSecmasterFinalReturn: async () => refusal(409, 'policy_ref_required') }));
  await openData(ui, 'lookup'); ui.$('trading-universe-on').value = '2020-01-02'; await ui.submit('trading-universe-form');
  assert.deepEqual(ui.named('tradingSecmasterUniverse')[0].slice(2), ['2020-01-02', null]); assert.match(allText(ui.$('trading-universe')), /30 securities.*Showing 1–25 of 30/s);
  await ui.click(buttonIn(ui.$('trading-universe'), 'Next page')); assert.match(allText(ui.$('trading-universe')), /T29/); assert.equal(ui.named('tradingSecmasterUniverse').length, 1);
  ui.$('trading-resolve-ticker').value = 'ABC'; ui.$('trading-resolve-on').value = '2020-01-02'; await ui.submit('trading-resolve-form');
  await ui.click(buttonIn(ui.$('trading-resolve'), `Read ${SECURITY}`)); assert.deepEqual(ui.named('tradingSecmasterSecurity')[0].slice(2), [SECURITY, null]);
  await ui.click(ui.$('trading-final-return-read')); assert.match(allText(ui.$('trading-final-return')), /policy reference or a plan pin digest is required/);
});

test('a lost session reaches the shell, which clears the workspace', async () => {
  for (const result of [refusal(401, 'unauthorized'), refusal(403, null, false)]) {
    const ui = await open(data({ tradingSecmasterProposals: async () => result })); await openData(ui, 'proposals');
    assert.match(ui.state.errors.at(-1), /session has expired/);
  }
});

test('clearing drops every answer, the open decision and any reply still on its way', async () => {
  let release; const ui = await open(data({ tradingArchiveStatus: () => new Promise(resolve => { release = () => resolve(ok({ state: 'ok' })); }) }));
  await openBuild(ui); await ui.click(buttonIn(ui.$('trading-proposal'), 'Run build')); await ui.click(ui.$('trading-data-archive')); await ui.click(ui.$('trading-archive-check'));
  ui.state.epoch++; ui.state.connectionId = 'two'; ui.view.clear(); release(); await settle();
  for (const id of ['trading-summary', 'trading-proposals', 'trading-proposal', 'trading-archive', 'trading-decision-detail']) assert.equal(ui.$(id).children.length, 0, id);
  assert.equal(ui.$('trading-decision-dialog').open, false); assert.equal(ui.$('trading-decision-confirm-text').textContent, '');
  assert.equal(ui.$('trading-panel-overview').hidden, false); assert.match(allText(ui.$('trading-readiness')), /Not known/);
  await confirm(ui); assert.match(ui.state.errors.at(-1), /no longer current/); assert.equal(ui.named('tradingRunBuild').length, 0);
});

test('a refresh keeps the open tab and proposal and reads them again', async () => {
  const ui = await open(data()); await openBuild(ui);
  ui.state.epoch++; ui.view.clear({ keepSelection: true }); await ui.view.load();
  assert.equal(ui.$('trading-data-panel-proposals').hidden, false); assert.match(allText(ui.$('trading-proposal')), new RegExp(ID)); assert.deepEqual(ui.named('tradingSecmasterProposal').at(-1).slice(2), [ID]);
});
