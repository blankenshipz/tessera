import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { ControlConnection } from '../connection.mjs';
import { createTradingView, fieldLabel, fieldValue, flatFields, localPage, PREVIEW_SCENARIOS, resolutionValues } from '../trading.mjs';
import { EXPOSURE_HEADS, TRADING_SURFACES, tradingContestants, tradingExposure, tradingOrderHealth, tradingPaperActivity, tradingPerformance, tradingPolicyHistory, tradingPromotionReadiness, tradingRiskLimits, tradingRiskRegime } from '../trading-terms.mjs';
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
const open = async (api, identity) => { const ui = viewFixture(createTradingView, { tradingRiskRegime: async () => refusal(404), tradingPromotionReadiness: async () => refusal(404), tradingPaperActivity: async () => refusal(404), tradingRiskLimits: async () => refusal(404), tradingPolicyHistory: async () => refusal(404), tradingExposure: async () => refusal(404), tradingExecutionHealth: async () => refusal(404), tradingPerformance: async () => refusal(404), tradingContestants: async () => refusal(404), ...api }, identity); await ui.view.load(); return ui; };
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
  assert.deepEqual(ui.calls.map(([name]) => name), ['tradingSummary', 'tradingRiskRegime', 'tradingPromotionReadiness', 'tradingPaperActivity', 'tradingRiskLimits', 'tradingPolicyHistory', 'tradingExposure', 'tradingExecutionHealth', 'tradingPerformance', 'tradingContestants'], 'only the overview is read, and nothing polls');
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
  assert.equal(ui.calls.length, 10); assert.equal(region.hidden, false); assert.equal(ui.$('trading-data-views').hidden, true);
  for (const name of ['status', 'proposals', 'lookup', 'archive']) assert.equal(ui.$(`trading-data-panel-${name}`).hidden, true, name);
  assert.match(allText(region), /Market data is not set up yet.*set up on the server by its owner/s); assert.doesNotMatch(allText(region), /operator/i);
  assert.equal(all(region, node => node.attributes.role === 'status').length, 1);
  await ui.click(buttonIn(region, 'Check again')); assert.equal(ui.calls.length, 20); assert.equal(region.hidden, false);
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
  assert.equal(ui.calls.length, 10, 'opening the tab computes nothing');
  for (const name of methods) assert.match(allText(region), new RegExp(TRADING_SURFACES[name].label));
  await ui.click(buttonIn(region, 'Load Timing IC')); assert.deepEqual(ui.calls.slice(10), [['tradingInspectDiagnosticsTimingIc', 'one', { offset: 0, limit: 25 }]]);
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

const unset = { state: 'not_configured', value: null, source: null };
const riskRegime = (changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2026-01-02T03:04:05Z',
  guardrails: { execution: 'paper_only', live_execution: { status: 'disabled', reason: 'Paper only.' }, kill_switch: { state: 'disengaged', source: 'operator_config', detail: 'x' }, plan: 'locked',
    drawdown_cap: unset, max_position_weight: { state: 'configured', value: 0.05, source: 'locked_plan' }, max_gross_exposure: { state: 'owner_only', value: null, source: 'locked_plan' },
    max_net_exposure: { state: 'unreadable', value: null, source: 'locked_plan' }, max_daily_turnover: { state: 'configured', value: null, source: 'locked_plan' } },
  walk_forward_plan: { state: 'planned', start: '2015-01-01', end: '2020-12-31', test_years: [2019, 2020] },
  latest_paper_run: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2026-01-01T00:00:00Z', unreadable_seasons: 0, truncated: false,
    coverage: { scheduled_days: 40, scored_days: 10, void_days: 2, scored_share: 0.25, first_scored_day: '2025-12-01', last_scored_day: '2025-12-12' },
    regimes: { state: 'not_recorded', regimes_covered: null, detail: 'x' }, drawdown: { state: 'recorded', drawdown: 0.03, drawdown_cap: 0.1, headroom: 0.07, recorded_at: '2026-01-01T00:00:00Z', detail: 'x' } }, ...changes });
const noRun = (changes = {}) => ({ state: 'no_paper_runs', problem: null, season_id: null, last_recorded_at: null, coverage: { scheduled_days: null, scored_days: null, void_days: null, scored_share: null, first_scored_day: null, last_scored_day: null },
  regimes: { state: 'not_recorded', regimes_covered: null, detail: 'x' }, drawdown: { state: 'not_recorded', drawdown: null, drawdown_cap: null, headroom: null, recorded_at: null, detail: 'x' }, ...changes });
const cardOf = ui => all(ui.$('trading-summary'), node => /\btrading-risk\b/.test(node.className ?? ''))[0];
const withRisk = answer => open({ tradingSummary: async () => ok(summary()), tradingRiskRegime: async () => answer });

test('the guardrails card shows configured values and names every other state', async () => {
  const ui = await withRisk(ok(riskRegime())); const text = allText(cardOf(ui));
  for (const part of [/Execution Paper only/, /Live execution Disabled/, /Kill switch Not engaged/, /Drawdown cap Not configured/, /Max position weight 5% of equity/, /Planned gross exposure Owner only/,
    /Max net exposure Unreadable/, /Max daily turnover Not recorded/, /Walk-forward plan 2015-01-01 to 2020-12-31, test years 2019, 2020/, /Season spring/, /Sessions scored 10 of 40 scheduled \(25%\)/,
    /Void sessions 2/, /Regimes covered Not recorded/, /Drawdown 3%/, /Drawdown headroom 7%/]) assert.match(text, part);
  assert.deepEqual(ui.state.errors, []);
});

test('without a usable paper run, one message replaces every paper metric', async () => {
  for (const [state, problem, message] of [['no_paper_runs', null, /No paper run is recorded/], ['data_not_configured', null, /Market data is not set up yet/], ['config_invalid', null, /settings on the server cannot be used/],
    ['not_installed', 'tessera_trading_tournament', /not installed on this instance \(tessera_trading_tournament\)\./], ['refused', 'chain_broken', /refused and is not shown \(chain_broken\)\./], ['refused', '<img src=x>', /refused and is not shown\./], ['other', null, /unrecognised state/]]) {
    const card = cardOf(await withRisk(ok(riskRegime({ latest_paper_run: noRun({ state, problem }) })))); const text = allText(card);
    assert.match(text, message); assert.equal(all(card, node => node.tagName === 'dl').length, 1, state);
    assert.doesNotMatch(text, /Sessions scored|headroom|Regimes covered|<img/, state);
  }
});

test('metrics that were not recorded never read as zero, and a breach is named', () => {
  const rows = latest => Object.fromEntries(tradingRiskRegime(riskRegime({ latest_paper_run: latest })).paperRows);
  const empty = rows(noRun({ state: 'ok' }));
  assert.equal(Object.keys(empty).length, 10); for (const [label, text] of Object.entries(empty)) assert.equal(text, 'Not recorded', label);
  assert.equal(rows({ state: 'ok', drawdown: { state: 'recorded', drawdown: 0.12, drawdown_cap: 0.1, headroom: -0.02 } })['Drawdown headroom'], '-2% (cap breached)');
  const check = changes => rows({ state: 'ok', drawdown: { state: 'recorded', drawdown: 0.1, drawdown_cap: 0.1, headroom: 0, ...changes } });
  assert.equal(check({})['Drawdown headroom'], '0% (cap breached)', 'the cap itself is a breach');
  assert.equal(check({ headroom: 0.01, breached: true })['Drawdown headroom'], '1% (cap breached)'); assert.equal(check({ headroom: 0.01, breached: false })['Drawdown headroom'], '1%');
  assert.equal(check({ contestant_id: 'alpha', contestants_checked: 2, contestants_without_drawdown: 0 })['Worst drawdown check'], 'alpha (2 contestants checked)');
  assert.equal(check({ contestant_id: null, contestants_checked: 3, contestants_without_drawdown: 1 })['Worst drawdown check'], 'Contestant not recorded (3 contestants checked, 1 without a drawdown)');
  assert.equal(rows(noRun({ state: 'ok', coverage: { void_days: 0 } }))['Void sessions'], '0', 'a recorded zero is a value');
  const bare = tradingRiskRegime({ guardrails: {}, latest_paper_run: {} }); assert.doesNotMatch(JSON.stringify(bare), /\d|null,null|undefined/);
  assert.match(tradingRiskRegime(riskRegime({ latest_paper_run: { ...noRun({ state: 'ok' }), unreadable_seasons: 1, truncated: true } })).paperNotes.join(' '), /could not be read: 1\..*more paper seasons/);
});

test('guardrails that cannot be read are a plain message, and the rest of the overview stays', async () => {
  for (const [answer, message] of [[refusal(404), /unavailable: this server does not provide them/], [refusal(500), /unavailable\. The Trading request failed/], [ok(null), /did not return a usable record/], [ok({ mode: 'paper' }), /did not return a usable record/]]) {
    const ui = await withRisk(answer); assert.equal(cardOf(ui), undefined); assert.match(allText(ui.$('trading-summary')), message);
    assert.match(allText(ui.$('trading-summary')), /Kill switch.*Installed packages/s); assert.deepEqual(ui.state.errors, []);
  }
  const ui = await withRisk(ok(riskRegime())); ui.view.clear(); assert.equal(ui.$('trading-summary').children.length, 0);
});

const PASSING = [['primary_comparison'], ['coverage', { value: 1, required: 0.9 }], ['scored_sessions', { value: 2, required: 2, detail: '2 scored; the first planned look needs 2.' }],
  ['drawdown', { value: 0.1, required: 0.25 }], ['stop_monitors'], ['planned_test']];
const gates = (changes = {}) => PASSING.map(([gate, extra]) => ({ gate, state: 'passed', detail: 'Fine.', value: null, required: null, recorded_at: null, ...extra, ...changes[gate] }));
const contestant = (label, state, changes) => ({ contestant_id: `id-${label}`, label, state, scored_days: 2, non_void_days: 2, gates: gates(changes) });
const reason = (code, detail, effect = 'blocks') => ({ effect, code, detail });
const paperSeason = (changes = {}) => ({ state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2026-01-01T00:00:00Z', unreadable_seasons: 0, truncated: false, promotable: true, scheduled_days: 3, scored_days: 2, void_days: 0,
  contestants_total: 2, contestants_eligible: 1, contestants_blocked: 1, contestants_not_determined: 0, contestants_truncated: false,
  contestants: [contestant('alpha', 'eligible'), contestant('beta', 'blocked', { drawdown: { state: 'failed', value: 0.3 } })], ...changes });
const noSeason = (changes = {}) => ({ state: 'no_paper_runs', problem: null, season_id: null, last_recorded_at: null, unreadable_seasons: 0, truncated: false, promotable: null, scheduled_days: null, scored_days: null, void_days: null,
  contestants_total: null, contestants_eligible: null, contestants_blocked: null, contestants_not_determined: null, contestants_truncated: false, contestants: [], ...changes });
const readiness = (changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2026-01-02T03:04:05Z', posture: { state: 'paper', plan: 'locked', execution: 'paper_only', detail: 'x' },
  live_approval: { state: 'none', detail: 'x' }, promotion: { state: 'eligible', reasons: [] }, latest_paper_season: paperSeason(), ...changes });
const promotionCard = ui => all(ui.$('trading-summary'), node => /\btrading-promotion\b/.test(node.className ?? ''))[0];
const withPromotion = answer => open({ tradingSummary: async () => ok(summary()), tradingRiskRegime: async () => ok(riskRegime()), tradingPromotionReadiness: async () => answer });

test('the promotion card follows the guardrails and gives the mode, the approval and each contestant', async () => {
  const ui = await withPromotion(ok(readiness())); const text = allText(promotionCard(ui));
  for (const part of [/Promotion readiness Eligible on the paper record/, /Mode Paper, with a locked Trading plan/, /Live execution Disabled/, /Live approval None\. Live execution is disabled; no live approval exists/, /Season spring/, /Sessions scored 2 of 3 scheduled/,
    /Contestants 2 \(1 eligible, 1 blocked, 0 not determined\)/, /alpha: Eligible on the paper record/, /beta: Blocked \(failed: drawdown\)/, /Coverage Passed\. 100%, 90% needed\./, /Drawdown Failed\. 30%, cap 25%\./, /the first planned look needs 2/]) assert.match(text, part);
  assert.match(allText(ui.$('trading-summary')), /Risk & regime guardrails.*Promotion readiness.*Vendor data/s); assert.deepEqual(ui.state.errors, []);
});

test('a blocked promotion lists its exact reasons, in data-only mode too', async () => {
  const ui = await withPromotion(ok(readiness({ posture: { state: 'data_only', plan: 'none' }, promotion: { state: 'blocked', reasons: [reason('data_only', 'Promotion needs a locked Trading plan.'), reason('no_paper_runs', 'No paper season has started.')] }, latest_paper_season: noSeason() })));
  const card = promotionCard(ui); const text = allText(card);
  assert.match(text, /Promotion readiness Blocked.*Promotion needs a locked Trading plan\..*No paper season has started\..*Mode Data only, without a Trading plan.*No paper run is recorded/s);
  assert.doesNotMatch(text, /Eligible|Sessions scored|Contestants/); assert.equal(all(card, node => node.dataset?.tone === 'good').length, 0);
});

test('without a usable season, one message replaces its rows', () => {
  for (const [state, problem, message] of [['data_not_configured', null, /not set up yet/], ['config_invalid', null, /cannot be used/], ['not_installed', 'tessera-trading-tournament', /\(tessera-trading-tournament\)\./], ['refused', 'ledger_tampered', /refused and is not shown \(ledger_tampered\)/], ['other', null, /unrecognised state/]]) {
    const view = tradingPromotionReadiness(readiness({ latest_paper_season: noSeason({ state, problem }) }));
    assert.match(view.seasonMessage, message); assert.deepEqual([view.seasonRows, view.contestants], [[], []]); assert.equal(view.status, 'Not determined', state);
  }
});

test('nothing reads as eligible or passed when a part of the answer is missing or disagrees', () => {
  const status = changes => tradingPromotionReadiness(readiness(changes)).status;
  assert.equal(status({}), 'Eligible on the paper record');
  for (const changes of [{ posture: {} }, { posture: { state: 'data_only' } }, { promotion: {} }, { promotion: { state: 'good', reasons: [] } }, { promotion: { state: 'eligible', reasons: [reason('x', 'Because.', 'unknown')] } },
    ...[{ promotable: false }, { promotable: null }, { contestants_eligible: 0 }, { contestants_eligible: null }, { unreadable_seasons: 1 }, { truncated: true }].map(change => ({ latest_paper_season: paperSeason(change) }))]) {
    const view = tradingPromotionReadiness(readiness(changes)); assert.equal(view.status, 'Not determined', JSON.stringify(changes)); assert.notEqual(view.tone, 'good'); assert.ok(view.reasons.length);
    for (const { title } of view.contestants) assert.doesNotMatch(title, /Eligible/);
  }
  const one = item => tradingPromotionReadiness(readiness({ latest_paper_season: paperSeason({ contestants: [item] }) })).contestants[0];
  const missing = one({ ...contestant('alpha', 'eligible'), gates: gates().filter(({ gate }) => gate !== 'drawdown') });
  assert.equal(missing.title, 'alpha: Not determined (no usable record: drawdown)'); assert.deepEqual(missing.rows.find(([label]) => label === 'Drawdown'), ['Drawdown', 'Not recorded.']);
  assert.match(one(contestant('alpha', 'eligible', { drawdown: { state: 'not_recorded', value: null, required: null, detail: 'No drawdown check is recorded.' } })).rows[4][1], /^Not recorded\. No drawdown check is recorded\.$/);
  assert.match(one(contestant('alpha', 'not_determined')).title, /Not determined \(every gate passed, but see the reasons above\)/); assert.equal(one({}).title.startsWith('Not recorded: Not determined'), true);
  assert.equal(tradingPromotionReadiness({ posture: {}, promotion: {} }), null);
  assert.match(tradingPromotionReadiness(readiness({ latest_paper_season: paperSeason({ contestants_truncated: true, contestants_total: 40, unreadable_seasons: 1, truncated: true }) })).notes.join(' '), /first 2 contestants of 40\..*could not be read: 1\..*more paper seasons/);
});

test('a readiness that cannot be read is a plain message on its own card', async () => {
  for (const [answer, message] of [[refusal(404), /Promotion readiness is unavailable: this server does not provide it/], [refusal(409, 'trading_module_disabled'), /Promotion readiness is unavailable\. .*not enabled/], [refusal(500), /Promotion readiness is unavailable/],
    [ok(null), /unavailable\. The control plane did not return a usable record/], [ok({ mode: 'paper' }), /did not return a usable record/]]) {
    const ui = await withPromotion(answer); assert.equal(promotionCard(ui), undefined); assert.match(allText(ui.$('trading-summary')), message);
    assert.ok(cardOf(ui)); assert.match(allText(ui.$('trading-summary')), /Kill switch.*Installed packages/s); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last readiness, marked as old, and a refusal drops it', async () => {
  let answer = async () => ok(readiness()); const ui = await open({ tradingSummary: async () => ok(summary()), tradingPromotionReadiness: () => answer() });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  answer = async () => refusal(503); await refresh(); await refresh();
  assert.ok(promotionCard(ui)); assert.equal(text().match(stale).length, 1, 'said once'); assert.match(text(), /alpha: Eligible/);
  answer = async () => { throw new Error('offline'); }; await refresh(); assert.ok(promotionCard(ui)); assert.match(text(), stale);
  answer = async () => ok(readiness()); await refresh(); assert.ok(promotionCard(ui)); assert.doesNotMatch(text(), stale);
  answer = async () => refusal(404); await refresh(); assert.equal(promotionCard(ui), undefined);
  answer = async () => refusal(503); await refresh(); assert.equal(promotionCard(ui), undefined, 'a dropped record does not come back');
  answer = async () => ok(readiness()); await refresh(); ui.view.clear(); assert.equal(ui.$('trading-summary').children.length, 0);
  answer = async () => refusal(503); await ui.view.load(); assert.equal(promotionCard(ui), undefined, 'nothing is kept across a sign-out');
});

test('when every overview read fails, the kept readiness itself says that it may be old', async () => {
  let down = null; const reply = value => async () => { if (down) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingRiskRegime: reply(riskRegime()), tradingPromotionReadiness: reply(readiness()) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (const failure of [() => refusal(503), () => refusal(null), () => refusal(500), () => refusal(408), () => refusal(429), () => { throw new Error('offline'); }]) {
    down = failure; await refresh(); await refresh();
    assert.ok(promotionCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once'); assert.match(text(), /alpha: Eligible/);
    down = null; await refresh(); assert.ok(promotionCard(ui)); assert.doesNotMatch(text(), stale);
  }
  for (const failure of [refusal(409, 'trading_module_disabled'), refusal(404), refusal(403), refusal(409, 'other'), ok(null)]) {
    down = () => failure; await refresh(); assert.equal(promotionCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
    down = () => refusal(503); await refresh(); assert.equal(promotionCard(ui), undefined, 'a dropped record does not come back');
    down = null; await refresh(); assert.ok(promotionCard(ui));
  }
});

test('a monitor gate says when its result was recorded', () => {
  const at = '2026-01-01T22:00:00+00:00'; const row = changes => tradingPromotionReadiness(readiness({ latest_paper_season: paperSeason({ contestants: [contestant('alpha', 'eligible', { drawdown: changes })] }) })).contestants[0].rows.find(([label]) => label === 'Drawdown')[1];
  assert.equal(row({ value: 0.1, required: 0.25, recorded_at: at }), `Passed. 10%, cap 25%. Fine. Result recorded ${at}.`);
  for (const missing of [null, undefined, '', 5]) assert.doesNotMatch(row({ recorded_at: missing }), /Result recorded/);
});

const paperRow = (seq, kind, detail, changes = {}) => ({ seq, kind, detail, trading_date: '2030-01-02', contestant_id: 'id-alpha', contestant: 'alpha', recorded_at: `2030-01-02T21:00:0${seq}Z`, ...changes });
const activitySeason = (changes = {}) => ({ state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-02T21:00:09Z', unreadable_seasons: 0, truncated: false, contestants_total: 2, scheduled_days: 3, scored_days: 1, void_days: 0,
  entries_committed: 3, missed_cutoffs: 1, sessions_total: 2, sessions: [{ trading_date: '2030-01-02', state: 'not_scored', entries_committed: 1, missed_cutoffs: 1, contestants_scored: 0 }, { trading_date: '2030-01-01', state: 'scored', entries_committed: 2, missed_cutoffs: 0, contestants_scored: 2 }],
  activity_total: 9, activity: [paperRow(9, 'entry_missed_cutoff', 'An entry arrived after the cutoff, so it does not count.'), paperRow(8, 'outcomes_recorded', 'The outcomes of the session were recorded.', { contestant_id: null, contestant: null })], ...changes });
const noActivity = (changes = {}) => activitySeason({ state: 'no_paper_runs', season_id: null, last_recorded_at: null, contestants_total: null, scheduled_days: null, scored_days: null, void_days: null, entries_committed: null, missed_cutoffs: null, sessions_total: null, sessions: [], activity_total: null, activity: [], ...changes });
const paperActivity = (changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2030-01-02T22:00:00Z', latest_paper_season: activitySeason(changes) });
const activityCard = ui => all(ui.$('trading-summary'), node => /\btrading-activity\b/.test(node.className ?? ''))[0];
const withActivity = answer => open({ tradingSummary: async () => ok(summary()), tradingRiskRegime: async () => ok(riskRegime()), tradingPromotionReadiness: async () => ok(readiness()), tradingPaperActivity: async () => answer });

test('the paper activity card follows the promotion readiness and shows the recorded activity', async () => {
  const ui = await withActivity(ok(paperActivity())); const text = allText(activityCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Recent paper activity.*not an order or a fill/, /Season spring/, /Contestants 2/, /Sessions scored 1 of 3 scheduled/, /Void sessions 0/, /Entries before the cutoff 3/, /Entries that missed the cutoff 1/, /Showing the newest 2 of 9 records\./,
    /Latest records What happened Session Contestant Recorded An entry arrived after the cutoff, so it does not count\. 2030-01-02 alpha 2030-01-02T21:00:09Z The outcomes of the session were recorded\. 2030-01-02 None/, /Latest sessions.*2030-01-02 Not scored 1 1 0 2030-01-01 Scored 2 0 2/]) assert.match(text, part);
  assert.match(allText(ui.$('trading-summary')), /Risk & regime guardrails.*Promotion readiness.*Recent paper activity.*Vendor data/s); assert.deepEqual(ui.state.errors, []);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(activityCard(ui))), nodes.findIndex(node => node.children?.includes(promotionCard(ui))) + 1, 'directly below');
});

test('without a usable season, one message replaces the activity', async () => {
  const ui = await withActivity(ok({ ...paperActivity(), latest_paper_season: noActivity() })); const text = allText(activityCard(ui));
  assert.match(text, /No paper run is recorded on this instance yet/); assert.doesNotMatch(text, /Latest records|Latest sessions|Contestants|Not recorded|\b0\b/);
  for (const [state, problem, message] of [['data_not_configured', null, /not set up yet/], ['config_invalid', null, /cannot be used/], ['not_installed', 'tessera-trading-tournament', /\(tessera-trading-tournament\)\./], ['refused', 'ledger_tampered', /refused and is not shown \(ledger_tampered\)/], ['other', null, /unrecognised state/]]) {
    const view = tradingPaperActivity({ latest_paper_season: noActivity({ state, problem }) }); assert.match(view.seasonMessage, message); assert.deepEqual([view.seasonRows, view.activity, view.sessions], [[], [], []]);
  }
});

test('activity figures that the server did not give are not recorded, never 0', async () => {
  const view = tradingPaperActivity(paperActivity({ contestants_total: null, scored_days: null, void_days: undefined, entries_committed: '3', missed_cutoffs: null, last_recorded_at: null, activity: [{}], sessions: [{}] }));
  assert.deepEqual(view.seasonRows.slice(1).map(([, value]) => value), Array(6).fill('Not recorded')); assert.deepEqual(view.sessions, [Array(5).fill('Not recorded')]); assert.deepEqual(view.activity, [['Not recorded', 'None', 'None', 'Not recorded']]);
  assert.match(tradingPaperActivity(paperActivity({ unreadable_seasons: 1, truncated: true, sessions_total: 8 })).notes.join(' '), /latest 2 of 8 sessions.*could not be read: 1\..*more paper seasons/);
  assert.match(allText(activityCard(await withActivity(ok(paperActivity({ activity: [], sessions: [], activity_total: 0, sessions_total: 0 }))))), /No activity is recorded in this season\..*No session has a record yet\./);
});

test('paper activity that cannot be read is a plain message, and the other cards stay', async () => {
  for (const [answer, message] of [[refusal(404), /Recent paper activity is unavailable: this server does not provide it/], [refusal(409, 'trading_module_disabled'), /Recent paper activity is unavailable\. .*not enabled/], [refusal(500), /Recent paper activity is unavailable/],
    [ok(null), /unavailable\. The control plane did not return a usable record/], [ok({ mode: 'paper' }), /did not return a usable record/], [ok(paperActivity({ activity: undefined })), /did not return a usable record/]]) {
    const ui = await withActivity(answer); assert.equal(activityCard(ui), undefined); assert.match(allText(ui.$('trading-summary')), message); assert.ok(promotionCard(ui)); assert.ok(cardOf(ui)); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last paper activity, marked as old, and a refusal drops it', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingPaperActivity: reply(paperActivity(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(500), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(activityCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once'); assert.match(text(), /An entry arrived after the cutoff/);
      down = null; await refresh(); assert.ok(activityCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(activityCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(activityCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(activityCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(activityCard(ui), undefined, 'nothing is kept across a sign-out');
});

const PLAN_DIGEST = `sha256:${'b'.repeat(64)}`;
const notice = (severity, code, subject, detail) => ({ severity, code, subject, detail });
const riskLimits = (changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2030-01-02T22:00:00Z',
  posture: { state: 'paper', plan: 'locked', execution: 'paper_only', detail: 'x' }, guardrails: riskRegime().guardrails,
  policy: { state: 'configured', experiment_id: 'exp-1', digest: PLAN_DIGEST, source: 'module_config' },
  notices: [notice('block', 'kill_switch_engaged', 'kill_switch', 'Paper actions are refused.'), notice('warning', 'archive_missing', 'trading.vendor', 'The configured local archive does not exist.'), notice('info', 'data_not_configured', 'vendor_data', 'Research data is not configured on this instance.')], ...changes });
const limitsCard = ui => all(ui.$('trading-summary'), node => /\btrading-limits\b/.test(node.className ?? ''))[0];
const withLimits = answer => open({ tradingSummary: async () => ok(summary()), tradingRiskRegime: async () => ok(riskRegime()), tradingPaperActivity: async () => ok(paperActivity()), tradingRiskLimits: async () => answer });

test('the risk and guardrails card is directly below the paper activity and shows what is in force', async () => {
  const ui = await withLimits(ok(riskLimits())); const text = allText(limitsCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Risk & guardrails Mode Paper, with a locked Trading plan Execution Paper only Live execution Disabled Kill switch Not engaged/, /Drawdown cap Not configured Max position weight 5% of equity Planned gross exposure Owner only Max net exposure Unreadable Max daily turnover Not recorded/,
    new RegExp(`Locked plan exp-1 Plan digest ${PLAN_DIGEST}`), /Notices Blocks Paper actions are refused\. Warnings The configured local archive does not exist \(trading\.vendor\)\. Information Research data is not configured on this instance\./]) assert.match(text, part);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(limitsCard(ui))), nodes.findIndex(node => node.children?.includes(activityCard(ui))) + 1, 'directly below');
  assert.ok(cardOf(ui), 'the risk and regime card stays'); assert.equal(all(limitsCard(ui), node => node.tagName === 'button').length, 0); assert.deepEqual(ui.state.errors, []);
});

test('the active limits name every state and never show a missing value as 0', async () => {
  const rows = changes => Object.fromEntries(tradingRiskLimits(riskLimits(changes)).rows);
  assert.equal(rows({ posture: { state: 'data_only' } }).Mode, 'Data only, without a Trading plan');
  for (const state of ['not_determined', 'live', null]) assert.equal(rows({ posture: { state } }).Mode, 'Not determined');
  for (const [state, shown] of [['not_configured', 'Not configured'], ['owner_only', 'Owner only'], ['unreadable', 'Unreadable'], ['not_recorded', 'Not recorded'], ['other', 'Not recorded']]) {
    const found = rows({ policy: { state, experiment_id: null, digest: null } }); assert.equal(found['Locked plan'], shown); assert.ok(!('Plan digest' in found));
  }
  const bareRows = rows({ guardrails: {}, posture: {}, live_execution: null, policy: { state: 'configured' } });
  assert.deepEqual(Object.values(bareRows), ['Not determined', 'Not recorded', 'Not recorded', 'Not known', ...Array(7).fill('Not recorded')]);
  assert.equal(rows({ guardrails: { max_net_exposure: { state: 'configured', value: 0 } } })['Max net exposure'], '0% of equity', 'a recorded 0 is a value');
  assert.match(allText(limitsCard(await withLimits(ok(riskLimits({ notices: [] }))))).replace(/\s+/g, ' '), /Notices None *$/);
  const view = tradingRiskLimits(riskLimits({ notices: [notice('info', 'kill_switch_not_configured', 'kill_switch', 'Check one with `tessera trading summary`.'), notice('odd', 'some_code', 'posture', null), 7] }));
  assert.deepEqual(view.notices.map(({ label, lines }) => [label, lines.length]), [['Warnings', 2], ['Information', 1]]); assert.deepEqual(view.notices[0].lines, ['Some code', 'Not recorded']); assert.doesNotMatch(view.notices[1].lines[0], /tessera trading/);
});

test('active limits that cannot be read are a plain message, and the other cards stay', async () => {
  for (const [answer, message] of [[refusal(404), /Risk & guardrails are unavailable: this server does not provide them\./], [refusal(409, 'trading_module_disabled'), /Risk & guardrails are unavailable\. .*not enabled/], [refusal(500), /Risk & guardrails are unavailable\./],
    ...[null, { mode: 'paper' }, riskLimits({ notices: null }), riskLimits({ policy: null })].map(value => [ok(value), /Risk & guardrails are unavailable\. The control plane did not return a usable record/])]) {
    const ui = await withLimits(answer); assert.equal(limitsCard(ui), undefined); assert.match(allText(ui.$('trading-summary')), message); assert.ok(activityCard(ui)); assert.ok(cardOf(ui)); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last active limits, marked as old, and a refusal drops them', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingRiskLimits: reply(riskLimits(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(500), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(limitsCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once'); assert.match(text(), /Paper actions are refused/);
      down = null; await refresh(); assert.ok(limitsCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(limitsCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(limitsCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(limitsCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(limitsCard(ui), undefined, 'nothing is kept across a sign-out');
});

const change = (changes = {}) => ({ id: 'mp-1', at: '2030-01-02T10:00:00Z', kind: 'module_configure', status: 'approved', detail: 'x', proposed_at: '2030-01-02T09:00:00Z', actor: 'human', actor_id: 'owner-1',
  configured_mode: 'plan', experiment_id: 'exp-1', version: null, digest: PLAN_DIGEST, ...changes });
const nobody = { actor_id: null, experiment_id: null, version: null, digest: null };
const policyHistory = (history = {}, changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2030-01-02T22:00:00Z',
  posture: { state: 'paper', plan: 'locked', execution: 'paper_only', detail: 'x' }, policy: { state: 'configured', experiment_id: 'exp-1', digest: PLAN_DIGEST, source: 'module_config' },
  kill_switch: { state: 'not_configured', source: null, detail: 'Check one with `tessera trading summary`.' }, module: { state: 'recorded', enabled: true, revision: 3, module_version: '0.1.0', updated_at: '2030-01-02T10:00:00Z' },
  history: { state: 'recorded', plan_changes: 'included', total: 3, truncated: false, changes: [change(), change({ kind: 'plan_lock', status: 'locked', configured_mode: null, version: 2, at: '2030-01-01T10:00:00Z' }),
    change({ kind: 'module_disable', status: 'withdrawn', configured_mode: null, ...nobody, actor: 'agent', at: '2029-12-31T10:00:00Z' })], ...history }, ...changes });
const changesCard = ui => all(ui.$('trading-summary'), node => /\btrading-changes\b/.test(node.className ?? ''))[0];
const withChanges = answer => open({ tradingSummary: async () => ok(summary()), tradingRiskLimits: async () => ok(riskLimits()), tradingPolicyHistory: async () => answer });

test('the policy and change history card is directly below the risk and guardrails and changes nothing', async () => {
  const ui = await withChanges(ok(policyHistory())); const text = allText(changesCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Policy & change history.*kill switch was changed is not stored/, new RegExp(`Mode Paper, with a locked Trading plan Active plan exp-1 Plan digest ${PLAN_DIGEST} Kill switch Not reported here Module Enabled Module revision 3 Module version 0\\.1\\.0`),
    new RegExp(`When Change Status By Plan 2030-01-02T10:00:00Z Change the module’s configuration or version \\(with a Trading plan\\) Approved Human account \\(owner-1\\) exp-1, ${PLAN_DIGEST}`),
    new RegExp(`Trading plan version Locked Human account \\(owner-1\\) exp-1, version 2, ${PLAN_DIGEST}`), /Disable the module Withdrawn Agent account None/]) assert.match(text, part);
  assert.doesNotMatch(text, /[{}]|tessera trading|Only the newest|owner only/);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(changesCard(ui))), nodes.findIndex(node => node.children?.includes(limitsCard(ui))) + 1, 'directly below');
  assert.equal(all(changesCard(ui), node => ['button', 'input', 'form'].includes(node.tagName)).length, 0); assert.deepEqual(ui.state.errors, []);
});

test('a caller who is not the owner sees the changes without the plan or the accounts', async () => {
  const value = policyHistory({ plan_changes: 'owner_only', total: 1, changes: [change(nobody)] }, { policy: { state: 'owner_only', experiment_id: null, digest: null } });
  const text = allText(changesCard(await withChanges(ok(value)))).replace(/\s+/g, ' ');
  assert.match(text, /Active plan Shown to the owner only Kill switch/); assert.match(text, /When Change Status By 2030-01-02T10:00:00Z .* Approved Human account Changes of Trading plans are shown to the owner only\. *$/);
  assert.doesNotMatch(text, /exp-1|sha256|owner-1|null|Plan digest/);
});

test('an empty, restricted, unreadable or shortened history says so', async () => {
  const bare = (state, plans = 'included', changes) => policyHistory({ state, plan_changes: plans, total: state === 'none_recorded' ? 0 : null, changes: [] }, changes);
  for (const [value, message] of [[bare('none_recorded'), /No policy or configuration changes are recorded yet\./], [bare('none_recorded', 'owner_only'), /No module changes are recorded yet\..*plans are shown to the owner only/s],
    [bare('restricted', 'owner_only', { module: { state: 'restricted' } }), /Module Not shown to this account.*may not read module changes/], [bare('unreadable', 'included', { module: { state: 'unreadable' } }), /Module Unreadable.*stored changes could not be read/]]) {
    const ui = await withChanges(ok(value)); const text = allText(changesCard(ui)).replace(/\s+/g, ' ');
    assert.match(text, message); assert.equal(all(changesCard(ui), node => node.tagName === 'table').length, 0); assert.deepEqual(ui.state.errors, []);
  }
  assert.match(allText(changesCard(await withChanges(ok(policyHistory({ total: 31, truncated: true }))))), /Only the newest 3 of 31 changes are shown\./);
});

test('policy history that cannot be read is a plain message, and the other cards stay', async () => {
  for (const [answer, message] of [[refusal(404), /history is unavailable: this server does not provide it\./], [refusal(409, 'trading_module_disabled'), /history is unavailable\. .*not enabled/], [refusal(409, 'module_disabled_on_server'), /history is unavailable\. .*not enabled/],
    [refusal(403), /history is unavailable\. .*permission/], [refusal(500), /history is unavailable\./], ...[null, { mode: 'paper' }, policyHistory({ changes: null })].map(value => [ok(value), /history is unavailable\. The control plane did not return a usable record/])]) {
    const ui = await withChanges(answer); assert.equal(changesCard(ui), undefined); assert.match(allText(ui.$('trading-summary')), message); assert.ok(limitsCard(ui)); assert.deepEqual(ui.state.errors, []);
  }
  assert.equal(tradingPolicyHistory(policyHistory()).changes.length, 3);
});

test('a transient failure keeps the last policy history, marked as old, and a refusal drops it', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingPolicyHistory: reply(policyHistory(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(changesCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once');
      down = null; await refresh(); assert.ok(changesCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(409, 'module_disabled_on_server'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(changesCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(changesCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(changesCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(changesCard(ui), undefined, 'nothing is kept across a sign-out');
});

const bookLimit = (state, limit = null, used = null, headroom = null) => ({ state, limit, used, headroom });
const position = (changes = {}) => ({ symbol: 'ABC', side: 'long', quantity: 4800, mark: 1.25, notional: 6000, cost_basis: null, ...changes });
const book = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', problem: null, session: '2030-01-02', marked_session: '2030-01-03', unfinished_session: null, price_basis: 'adjusted_tape', synthetic: false,
  positions_total: 2, positions_without_mark: 0, gross_exposure: 7000.5, net_exposure: 4999.5, cash: 5000.5, equity: 10000, max_gross: bookLimit('recorded', 0.8, 0.70005, 0.09995), max_position_weight: bookLimit('not_set', null, 0.6),
  truncated: false, positions: [position(), position({ symbol: 'XYZ', side: 'short', quantity: -500.25, mark: 2, notional: -1000.5 })], record_digest: 'd'.repeat(64), ...changes });
const noFigures = { marked_session: null, synthetic: null, positions_total: null, positions_without_mark: null, gross_exposure: null, net_exposure: null, cash: null, equity: null, max_gross: bookLimit('not_recorded'), max_position_weight: bookLimit('not_recorded'), positions: [], record_digest: null };
const exposureAnswer = (books = [book()], season = {}, changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2030-01-03T22:00:00Z', posture: { state: 'paper', plan: 'locked', execution: 'paper_only', detail: 'x' },
  latest_paper_season: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: books.length, books_truncated: false, books, ...season }, ...changes });
const exposureCard = ui => all(ui.$('trading-summary'), node => /\btrading-exposure\b/.test(node.className ?? ''))[0];
const withExposure = answer => open({ tradingSummary: async () => ok(summary()), tradingPolicyHistory: async () => ok(policyHistory()), tradingExposure: async () => answer });
const exposureText = async (...given) => allText(exposureCard(await withExposure(ok(exposureAnswer(...given))))).replace(/\s+/g, ' ');

test('the exposure card is directly below the policy history and labels every figure', async () => {
  const ui = await withExposure(ok(exposureAnswer())); const text = allText(exposureCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Paper positions & exposure Paper only Simulated books .*never live positions.*not shares.*not prices/, /Mode Paper, with a locked Trading plan Live execution Disabled Season spring Last recorded 2030-01-03T14:00:00Z Contestants 1/,
    /alpha: 2 open paper positions Decided in session 2030-01-02 Marked in session 2030-01-03 Open positions 2 Gross exposure 7,000\.5 Net exposure 4,999\.5 Cash 5,000\.5 Equity 10,000/,
    /Max gross exposure 80% of equity, used 70\.005%, headroom 9\.995% Max position weight No limit set, used 60% of equity Record digest d{64}/,
    /Quantity \(adjusted-tape units\) Mark \(adjusted tape value\) Notional Cost basis ABC Long 4,800 1\.25 6,000 Unavailable XYZ Short -500\.25 2 -1,000\.5 Unavailable *$/]) assert.match(text, part);
  assert.doesNotMatch(text, /[{}$]|null|synthetic|Showing/);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(exposureCard(ui))), nodes.findIndex(node => node.children?.includes(changesCard(ui))) + 1, 'directly below');
  assert.equal(all(exposureCard(ui), node => ['button', 'input', 'form'].includes(node.tagName)).length, 0); assert.deepEqual(ui.state.errors, []);
  assert.equal(all(exposureCard(ui), node => node.tagName === 'details')[0].open, true, 'a single book is open');
});

test('a season without a book to show says why', async () => {
  for (const [state, problem, message] of [['no_paper_runs', null, /No paper run is recorded/], ['data_not_configured', null, /not set up yet/], ['config_invalid', null, /cannot be used/], ['not_installed', 'tessera-trading-tournament', /\(tessera-trading-tournament\)\./], ['refused', 'ledger_tampered', /not shown \(ledger_tampered\)/], ['other', null, /unrecognised state/]]) {
    const text = await exposureText([], { state, problem, season_id: null, contestants_total: null }); assert.match(text, message); assert.match(text, /Paper only/); assert.doesNotMatch(text, /Contestants|\b0\b/);
  }
  assert.match(await exposureText([]), /No contestant has joined this season yet\./);
});

test('a flat, unstarted or damaged book is named as such and gives no figure', async () => {
  const flat = await exposureText([book({ positions_total: 0, positions: [], gross_exposure: 0, net_exposure: -0, cash: 10000 })]);
  assert.match(flat, /alpha: No open paper positions No open paper positions\. .*Gross exposure 0 Net exposure 0 Cash 10,000/);
  const none = await exposureText([book({ ...noFigures, state: 'no_paper_days', session: null, unfinished_session: '2030-01-04' })]);
  assert.match(none, /alpha: No paper days No completed paper day is recorded for this contestant yet\. A later paper day \(2030-01-04\) was started but is not finished\. *$/);
  const damaged = await exposureText([book({ ...noFigures, state: 'damaged', problem: 'day_record_damaged' }), book()]);
  assert.match(damaged, /alpha: Damaged record The newest paper day \(2030-01-02\) cannot be used: .*does not match its own digest\. No earlier day is shown in its place\. alpha: 2 open/);
  assert.match(await exposureText([book({ ...noFigures, state: 'damaged', problem: 'some_new_problem' })]), /cannot be used: some new problem\./);
  for (const text of [none, damaged.split('alpha: 2 open')[0]]) assert.doesNotMatch(text, /Gross|Cash|Equity/);
});

test('missing exposure figures are unavailable, never 0, and hidden limits say so', async () => {
  const gaps = { positions_total: 1, positions_without_mark: 1, gross_exposure: null, net_exposure: null, cash: null, equity: null, max_gross: bookLimit('owner_only'), max_position_weight: bookLimit('owner_only'), record_digest: null, positions: [position({ mark: null, notional: null })] };
  const text = await exposureText([book(gaps)]);
  assert.match(text, /Gross exposure Unavailable Net exposure Unavailable Cash Unavailable Equity Unavailable Max gross exposure Owner only Max position weight Owner only Open paper/);
  assert.match(text, /ABC Long 4,800 Unavailable Unavailable Unavailable Positions without a recorded mark: 1\./); assert.doesNotMatch(text, /Record digest/);
  const limits = max_gross => Object.fromEntries(tradingExposure(exposureAnswer([book({ max_gross })])).books[0].rows)['Max gross exposure'];
  assert.equal(limits(bookLimit('recorded', 0.5, 0.7, -0.2)), '50% of equity, used 70%, headroom -20% (limit breached)');
  assert.equal(limits(bookLimit('recorded', 0.5)), '50% of equity, used unavailable, headroom unavailable'); assert.equal(limits(bookLimit('not_recorded')), 'Unavailable'); assert.equal(limits(bookLimit('not_set')), 'No limit set');
  const small = tradingExposure(exposureAnswer([book({ positions_total: 1, positions: [position({ quantity: 0.0000123, mark: 0.00004, notional: -0.0012 })] })])).books[0].positions[0];
  assert.deepEqual(small.slice(2, 5), ['0.0000123', '0.00004', '-0.0012'], 'a small figure is not rounded to 0'); assert.equal(small.length, EXPOSURE_HEADS.length);
});

test('shortened lists, an unfinished day and synthetic prices are noted', async () => {
  const text = await exposureText([book({ positions_total: 60, truncated: true, synthetic: true, unfinished_session: '2030-01-04' })], { contestants_total: 25, books_truncated: true, unreadable_seasons: 1, truncated: true });
  for (const part of [/The prices of this book are synthetic\./, /Showing the largest 2 of 60 positions\. The totals cover all of them\./, /\(2030-01-04\) was started but is not finished\. This book is the one from before that day\./, /Showing the first 1 of 25 contestants\./, /could not be read: 1\./, /more paper seasons than were checked/]) assert.match(text, part);
});

test('exposure that cannot be read or used is a plain message, and the other cards stay', async () => {
  const malformed = [null, [], { mode: 'paper' }, exposureAnswer([], {}, { mode: 'live' }), exposureAnswer([], {}, { live_execution: { status: 'enabled' } }), exposureAnswer([], {}, { posture: null }), exposureAnswer([], {}, { latest_paper_season: [] }),
    exposureAnswer([], { books: null }), exposureAnswer([], { contestants_total: 2 }), exposureAnswer([book()], { contestants_total: null }), ...[null, 'x', book({ state: 'other' }), book({ state: 'constructor' }), book({ price_basis: 'usd' }), book({ positions: null }), book({ positions: [null] }), book({ positions: [] }), book({ positions_total: 1 }), book({ positions_total: null }),
      book({ cash: '5' }), book({ equity: {} }), book({ max_gross: null }), book({ max_gross: bookLimit('other') }), book({ max_gross: bookLimit('recorded', '1') }), ...[{ side: 'flat' }, { symbol: null }, { quantity: null }, { mark: '1' }, { notional: [] }].map(change => book({ positions_total: 1, positions: [position(change)] }))].map(item => exposureAnswer([item]))];
  for (const [answer, message] of [[refusal(404), /exposure are unavailable: this server does not provide them\./], [refusal(409, 'trading_module_disabled'), /exposure are unavailable\. .*not enabled/], [refusal(409, 'module_disabled_on_server'), /exposure are unavailable\. The Trading module .*not enabled/],
    [refusal(403), /exposure are unavailable\. .*permission/], [refusal(500), /exposure are unavailable\./], ...malformed.map(value => [ok(value), /exposure are unavailable\. The control plane did not return a usable record/])]) {
    const ui = await withExposure(answer); assert.equal(exposureCard(ui), undefined, JSON.stringify(answer)); assert.match(allText(ui.$('trading-summary')), message); assert.ok(changesCard(ui)); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last exposure, marked as old, and a refusal drops it', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingExposure: reply(exposureAnswer(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(exposureCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once');
      down = null; await refresh(); assert.ok(exposureCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(409, 'module_disabled_on_server'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(exposureCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(exposureCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(exposureCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(exposureCard(ui), undefined, 'nothing is kept across a sign-out');
});

test('a late exposure answer for a former project, session or request is not shown', async () => {
  const named = name => ok(exposureAnswer([book({ contestant: name })]));
  for (const change of [ui => { ui.state.project = { id: 'p2' }; }, ui => { ui.state.connectionId = 'two'; ui.state.epoch += 1; }, () => {}]) {
    const waiting = []; const ui = viewFixture(createTradingView, { tradingSummary: async () => ok(summary()), ...Object.fromEntries(['RiskRegime', 'PromotionReadiness', 'PaperActivity', 'RiskLimits', 'PolicyHistory', 'ExecutionHealth', 'Performance', 'Contestants'].map(name => [`trading${name}`, async () => refusal(404)])),
      tradingExposure: () => new Promise(resolve => waiting.push(resolve)) });
    const first = ui.view.load(); await settle(); change(ui); const second = ui.view.load(); await settle(); assert.equal(waiting.length, 2);
    waiting[1](named('current')); await second; waiting[0](named('former')); await first; await settle();
    assert.match(allText(exposureCard(ui)), /current: 2 open/); assert.doesNotMatch(allText(ui.$('trading-summary')), /former/); assert.deepEqual(ui.state.errors, []);
  }
});

const orderCounts = (changes = {}) => ({ submitted: 3, filled: 1, partially_filled: 1, unfilled: 1, buys: 2, sells: 1, skipped: null, blocked: null, rejected: null, ...changes });
const noOrders = orderCounts({ submitted: 0, filled: 0, partially_filled: 0, unfilled: 0, buys: 0, sells: 0 });
const noCounts = orderCounts({ submitted: null, filled: null, partially_filled: null, unfilled: null, buys: null, sells: null });
const abandonedDay = (changes = {}) => ({ session: '2029-12-28', reason: 'the cut was lost', reason_truncated: false, record_digest: 'e'.repeat(64), ...changes });
const entrant = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', problem: null, problem_session: null, paper_days: 5, paper_days_truncated: false, days_without_orders: 4, last_session: '2030-01-02', last_fill_session: '2030-01-03',
  unfinished_session: null, synthetic: false, orders: orderCounts(), guard_trimmed_days: 1, guard_interventions: 2, abandoned_days: 1, abandoned_days_truncated: false, recent_abandoned: [abandonedDay()], record_digest: 'd'.repeat(64), ...changes });
const noDays = { state: 'no_paper_days', paper_days: 0, days_without_orders: null, last_session: null, last_fill_session: null, synthetic: null, orders: noCounts, guard_trimmed_days: null, guard_interventions: null, abandoned_days: 0, recent_abandoned: [], record_digest: null };
const damagedDays = { ...noDays, state: 'damaged', problem: 'day_orders_invalid', problem_session: '2030-01-02', paper_days: null, abandoned_days: null };
const ordersAnswer = (contestants = [entrant()], season = {}, changes = {}) => ({ mode: 'paper', live_execution: { status: 'disabled', reason: 'Paper only.' }, generated_at: '2030-01-03T22:00:00Z', posture: { state: 'paper', plan: 'locked', execution: 'paper_only', detail: 'x' },
  latest_paper_season: { state: 'ok', problem: null, season_id: 'spring', last_recorded_at: '2030-01-03T14:00:00Z', unreadable_seasons: 0, truncated: false, contestants_total: contestants.length, contestants_truncated: false, contestants, ...season }, ...changes });
const ordersCard = ui => all(ui.$('trading-summary'), node => /\btrading-orders\b/.test(node.className ?? ''))[0];
const withOrders = answer => open({ tradingSummary: async () => ok(summary()), tradingExposure: async () => ok(exposureAnswer()), tradingExecutionHealth: async () => answer });
const ordersText = async (...given) => allText(ordersCard(await withOrders(ok(ordersAnswer(...given))))).replace(/\s+/g, ' ');

test('the order health card is directly below the exposure and labels every count', async () => {
  const ui = await withOrders(ok(ordersAnswer())); const text = allText(ordersCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Paper order & execution health Paper only Simulated orders .*never live orders.*no latency is shown/, /Mode Paper, with a locked Trading plan Live execution Disabled Season spring Last recorded 2030-01-03T14:00:00Z Contestants 1/,
    /alpha: 3 paper orders Paper days read 5 Days without orders 4 Last session 2030-01-02 Last fill session 2030-01-03 Submitted 3 Filled 1 Partially filled 1 Unfilled 1 Buys 2 Sells 1/,
    /Skipped Not recorded Blocked Not recorded Rejected Not recorded Days trimmed by the guard 1 Guard interventions 2 Abandoned days 1 Newest record digest d{64}/,
    /Recent abandoned days, newest first Session Reason 2029-12-28 the cut was lost *$/]) assert.match(text, part);
  assert.doesNotMatch(text, /[{}$]|null|synthetic|Showing|Unavailable|Owner only/);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(ordersCard(ui))), nodes.findIndex(node => node.children?.includes(exposureCard(ui))) + 1, 'directly below');
  assert.equal(all(ordersCard(ui), node => ['button', 'input', 'form'].includes(node.tagName)).length, 0); assert.deepEqual(ui.state.errors, []);
  assert.equal(all(ordersCard(ui), node => node.tagName === 'details')[0].open, true, 'a single contestant is open');
});

test('a season without order health to show says why', async () => {
  for (const [state, problem, message] of [['no_paper_runs', null, /No paper run is recorded/], ['data_not_configured', null, /not set up yet/], ['config_invalid', null, /cannot be used/], ['not_installed', 'tessera-trading-tournament', /\(tessera-trading-tournament\)\./], ['refused', 'ledger_tampered', /not shown \(ledger_tampered\)/], ['other', null, /unrecognised state/]]) {
    const text = await ordersText([], { state, problem, season_id: null, contestants_total: null }); assert.match(text, message); assert.match(text, /Paper only/); assert.doesNotMatch(text, /Contestants|\b0\b/);
  }
  assert.match(await ordersText([]), /No contestant has joined this season yet\./);
});

test('a contestant without orders, without days or with a damaged day is named as such', async () => {
  const idle = await ordersText([entrant({ orders: noOrders, days_without_orders: 5, last_fill_session: null, abandoned_days: 0, recent_abandoned: [] })]);
  assert.match(idle, /alpha: No paper orders recorded No paper orders recorded in the days read\. .*Last fill session Unavailable Submitted 0 Filled 0 .*Rejected Not recorded/); assert.doesNotMatch(idle, /Recent abandoned/);
  const none = await ordersText([entrant({ ...noDays, unfinished_session: '2030-01-04' })]);
  assert.match(none, /alpha: No paper days No completed paper day is recorded for this contestant yet\. A later paper day \(2030-01-04\) was started but is not finished\. *$/);
  assert.match(await ordersText([entrant({ ...noDays, abandoned_days: 1, recent_abandoned: [abandonedDay()] })]), /for this contestant yet\. Abandoned days 1 Recent abandoned days, newest first Session Reason 2029-12-28 the cut was lost/);
  const damaged = await ordersText([entrant(damagedDays), entrant()]);
  assert.match(damaged, /alpha: Damaged record The paper day of 2030-01-02 cannot be used: the orders in the day file are not usable\. No count is shown, .* alpha: 3 paper orders/);
  for (const text of [none, damaged.split('alpha: 3 paper')[0]]) assert.doesNotMatch(text, /Submitted|Filled|Skipped|Guard/);
  assert.match(await ordersText([entrant({ ...damagedDays, problem: 'day_folder_unreadable', problem_session: null })]), /The record of paper days cannot be used: its folder cannot be read\./);
  assert.match(await ordersText([entrant({ ...damagedDays, problem: 'some_new_problem' })]), /cannot be used: some new problem\./);
});

test('hidden reasons are owner only, long ones are marked, and missing guard figures are unavailable', async () => {
  const text = await ordersText([entrant({ guard_trimmed_days: null, guard_interventions: null, record_digest: null, recent_abandoned: [abandonedDay({ reason: null, reason_truncated: null, record_digest: null })] })]);
  assert.match(text, /Days trimmed by the guard Unavailable Guard interventions Unavailable/); assert.match(text, /2029-12-28 Owner only *$/); assert.doesNotMatch(text, /digest/);
  const reason = day => tradingOrderHealth(ordersAnswer([entrant({ recent_abandoned: [abandonedDay(day)] })])).contestants[0].abandoned[0][1];
  assert.equal(reason({ reason: 'x'.repeat(500) }), 'x'.repeat(500)); assert.equal(reason({ reason: 'x'.repeat(500), reason_truncated: true }), `${'x'.repeat(500)}… (shortened)`);
  assert.equal(reason({ reason: '😀'.repeat(500) }), '😀'.repeat(500), 'counted by code point'); assert.equal(reason({ reason: `${'x'.repeat(499)}😀y` }), `${'x'.repeat(499)}😀… (shortened)`);
});

test('days that the server did not read are said to be unread, never missing', async () => {
  const unread = { ...noDays, state: 'not_read', paper_days: null, paper_days_truncated: true };
  const text = await ordersText([entrant({ ...unread, abandoned_days: null, abandoned_days_truncated: true })]);
  assert.match(text, /alpha: Paper days not read This contestant has completed paper days, but none was read, .*No count is shown\. Abandoned days Not read There are abandoned days, but none was read/); assert.doesNotMatch(text, /No paper|Submitted|null|cover only|Only the newest/);
  assert.match(await ordersText([entrant({ ...unread, abandoned_days: 1, recent_abandoned: [abandonedDay()] })]), /Paper days not read .*Abandoned days 1 Recent abandoned days/);
  assert.match(await ordersText([entrant({ abandoned_days: null, abandoned_days_truncated: true, recent_abandoned: [] })]), /alpha: 3 paper orders .*Abandoned days Not read/);
});

test('shortened order lists, an unfinished day and synthetic prices are noted', async () => {
  const text = await ordersText([entrant({ paper_days: 30, paper_days_truncated: true, abandoned_days: 30, abandoned_days_truncated: true, synthetic: true, unfinished_session: '2030-01-04' })], { contestants_total: 25, contestants_truncated: true, unreadable_seasons: 1, truncated: true });
  for (const part of [/newest paper day are synthetic\./, /cover only the newest 30 paper days\. There are older ones\./, /Showing the newest 1 of 30 abandoned days\./, /Only the newest 30 abandoned days were read\./, /\(2030-01-04\) was started but is not finished\. It is not counted\./, /Showing the first 1 of 25 contestants\./, /could not be read: 1\./, /more paper seasons than were checked/]) assert.match(text, part);
});

test('order health notes name one day in the singular and other counts in the plural', () => {
  const notes = total => tradingOrderHealth(ordersAnswer([entrant({ paper_days: total, paper_days_truncated: true, days_without_orders: 0, abandoned_days: total, abandoned_days_truncated: true,
    recent_abandoned: Array.from({ length: total }, () => abandonedDay()) })])).contestants[0].notes;
  assert.deepEqual(notes(1), ['The counts cover only the newest 1 paper day. There are older ones.', 'Only the newest 1 abandoned day was read. There are older ones.']);
  assert.deepEqual(notes(2), ['The counts cover only the newest 2 paper days. There are older ones.', 'Only the newest 2 abandoned days were read. There are older ones.']);
});

test('order health that cannot be read or used is a plain message, and the other cards stay', async () => {
  const malformed = [null, [], { mode: 'paper' }, ordersAnswer([], {}, { mode: 'live' }), ordersAnswer([], {}, { live_execution: { status: 'enabled' } }), ordersAnswer([], {}, { posture: null }), ordersAnswer([], {}, { latest_paper_season: [] }),
    ordersAnswer([], { contestants: null }), ordersAnswer([], { contestants_total: 2 }), ordersAnswer([entrant()], { contestants_total: null }), ordersAnswer([entrant()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { paper_days: null }, { paper_days: 0 }, { paper_days_truncated: null }, { last_session: null }, { last_fill_session: 5 }, { days_without_orders: 6 }, { guard_trimmed_days: '1' }, { guard_interventions: -1 },
      { orders: null }, { orders: noCounts }, ...[{ submitted: 4 }, { filled: 1.5 }, { buys: 3 }, { sells: '1' }, { skipped: 0 }, { rejected: 2 }].map(change => ({ orders: orderCounts(change) })),
      { abandoned_days: null }, { abandoned_days: 0 }, { recent_abandoned: null }, { recent_abandoned: [] }, { recent_abandoned: [null] }, ...[{ session: null }, { reason: 5 }, { reason: '' }, { reason_truncated: 'no' }].map(change => ({ recent_abandoned: [abandonedDay(change)] })),
      { ...noDays, paper_days: 1 }, { ...noDays, state: 'not_read' }, { ...noDays, state: 'not_read', paper_days: null }, { ...noDays, abandoned_days: null }].map(entrant)].map(item => ordersAnswer([item]))];
  for (const [answer, message] of [[refusal(404), /health is unavailable: this server does not provide it\./], [refusal(409, 'trading_module_disabled'), /health is unavailable\. .*not enabled/], [refusal(409, 'module_disabled_on_server'), /health is unavailable\. The Trading module .*not enabled/],
    [refusal(403), /health is unavailable\. .*permission/], [refusal(500), /health is unavailable\./], ...malformed.map(value => [ok(value), /health is unavailable\. The control plane did not return a usable record/])]) {
    const ui = await withOrders(answer); assert.equal(ordersCard(ui), undefined, JSON.stringify(answer)); assert.match(allText(ui.$('trading-summary')), message); assert.ok(exposureCard(ui)); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last order health, marked as old, and a refusal drops it', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingExecutionHealth: reply(ordersAnswer(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(ordersCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once');
      down = null; await refresh(); assert.ok(ordersCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(409, 'module_disabled_on_server'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(ordersCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(ordersCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(ordersCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(ordersCard(ui), undefined, 'nothing is kept across a sign-out');
});

test('a late order health answer for a former project, session or request is not shown', async () => {
  const named = name => ok(ordersAnswer([entrant({ contestant: name })]));
  for (const change of [ui => { ui.state.project = { id: 'p2' }; }, ui => { ui.state.connectionId = 'two'; ui.state.epoch += 1; }, () => {}]) {
    const waiting = []; const ui = viewFixture(createTradingView, { tradingSummary: async () => ok(summary()), ...Object.fromEntries(['RiskRegime', 'PromotionReadiness', 'PaperActivity', 'RiskLimits', 'PolicyHistory', 'Exposure', 'Performance', 'Contestants'].map(name => [`trading${name}`, async () => refusal(404)])),
      tradingExecutionHealth: () => new Promise(resolve => waiting.push(resolve)) });
    const first = ui.view.load(); await settle(); change(ui); const second = ui.view.load(); await settle(); assert.equal(waiting.length, 2);
    waiting[1](named('current')); await second; waiting[0](named('former')); await first; await settle();
    assert.match(allText(ordersCard(ui)), /current: 3 paper orders/); assert.doesNotMatch(allText(ui.$('trading-summary')), /former/); assert.deepEqual(ui.state.errors, []);
  }
});

const runner = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'recorded', problem: null, problem_session: null, paper_days: 7, paper_days_truncated: false, budget_reached: false, last_session: '2030-01-08', marked_session: '2030-01-09', unfinished_session: null, synthetic: false,
  starting_equity: 100000, latest_equity: 104000, cumulative_return_pct: 4, max_drawdown_pct: 25, winning_days: 3, losing_days: 3, flat_days: 1, record_digest: 'd'.repeat(64), ...changes });
const noCurve = { cumulative_return_pct: null, max_drawdown_pct: null, winning_days: null, losing_days: null, flat_days: null };
const noResults = { ...noCurve, last_session: null, marked_session: null, synthetic: null, starting_equity: null, latest_equity: null, record_digest: null };
const unstarted = { ...noResults, state: 'no_paper_days', paper_days: 0 };
const leftOut = { ...noResults, state: 'not_read', last_session: '2030-01-08', paper_days_truncated: true, budget_reached: true };
const missingRun = { ...noResults, state: 'day_missing', paper_days: 2, last_session: '2030-01-03', missing_session: '2030-01-04' };
const damagedRun = { ...noResults, state: 'damaged', problem: 'day_chain_broken', problem_session: '2030-01-04', paper_days: null };
const performanceAnswer = (contestants = [runner()], season = {}, changes = {}) => ordersAnswer(contestants, season, changes);
const performanceCard = ui => all(ui.$('trading-summary'), node => /\btrading-performance\b/.test(node.className ?? ''))[0];
const withPerformance = answer => open({ tradingSummary: async () => ok(summary()), tradingExecutionHealth: async () => ok(ordersAnswer()), tradingPerformance: async () => answer });
const performanceText = async (...given) => allText(performanceCard(await withPerformance(ok(performanceAnswer(...given))))).replace(/\s+/g, ' ');

test('the performance card is directly below the order health and labels every figure', async () => {
  const ui = await withPerformance(ok(performanceAnswer())); const text = allText(performanceCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Paper performance & drawdown Paper only Simulated results .*never live results.*Amounts are simulated, .*adjusted tape values.*largest fall from an earlier peak/, /Mode Paper, with a locked Trading plan Live execution Disabled Season spring Last recorded 2030-01-03T14:00:00Z Contestants 1/,
    /alpha: 4% return, 7 paper days Paper days 7 Last session 2030-01-08 Marked in session 2030-01-09 Starting equity 100,000 Latest equity 104,000 Cumulative return 4% Maximum drawdown 25% Winning days 3 Losing days 3 Flat days 1 Newest record digest d{64} *$/]) assert.match(text, part);
  assert.doesNotMatch(text, /[{}$]|null|synthetic|Showing|Not shown|Not recorded/);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(performanceCard(ui))), nodes.findIndex(node => node.children?.includes(ordersCard(ui))) + 1, 'directly below');
  assert.equal(all(performanceCard(ui), node => ['button', 'input', 'form'].includes(node.tagName)).length, 0); assert.deepEqual(ui.state.errors, []);
  assert.equal(all(performanceCard(ui), node => node.tagName === 'details')[0].open, true, 'a single contestant is open');
  const several = await withPerformance(ok(performanceAnswer([runner(), runner({ contestant: 'beta' })]))); assert.deepEqual(all(performanceCard(several), node => node.tagName === 'details').map(node => node.open), [false, false]);
});

test('a season without performance to show says why', async () => {
  for (const [state, problem, message] of [['no_paper_runs', null, /No paper run is recorded/], ['data_not_configured', null, /not set up yet/], ['config_invalid', null, /cannot be used/], ['not_installed', 'tessera-trading-tournament', /\(tessera-trading-tournament\)\./], ['refused', 'ledger_tampered', /not shown \(ledger_tampered\)/], ['other', null, /unrecognised state/]]) {
    const text = await performanceText([], { state, problem, season_id: null, contestants_total: null }); assert.match(text, message); assert.match(text, /Paper only/); assert.doesNotMatch(text, /Contestants|\b0\b/);
  }
  assert.match(await performanceText([]), /No contestant has joined this season yet\./);
});

test('a contestant without days or with a damaged day is named as such and has no figure', async () => {
  const none = await performanceText([runner({ ...unstarted, unfinished_session: '2030-01-04' })]);
  assert.match(none, /alpha: No paper days No completed paper day is recorded for this contestant yet\. A later paper day \(2030-01-04\) was started but is not finished\. *$/);
  const damaged = await performanceText([runner(damagedRun), runner()]);
  assert.match(damaged, /alpha: Damaged record The paper day of 2030-01-04 cannot be used: it does not follow the paper day recorded before it, .*\. No figure is shown, .* alpha: 4% return/);
  for (const text of [none, damaged.split('alpha: 4%')[0]]) assert.doesNotMatch(text, /Cumulative|equity \d|Winning|Not shown/);
  assert.match(await performanceText([runner({ ...damagedRun, problem: 'day_folder_unreadable', problem_session: null })]), /The record of paper days cannot be used: its folder cannot be read\./);
  assert.match(await performanceText([runner({ ...damagedRun, problem: 'book_invalid' })]), /the book or the starting cash in the day file is not usable\./);
  assert.match(await performanceText([runner({ ...damagedRun, problem: 'some_new_problem' })]), /cannot be used: some new problem\./);
});

test('a newest paper day without a file is said plainly and no older figure is shown', async () => {
  const text = await performanceText([runner(missingRun)]);
  assert.match(text, /alpha: Paper day missing The season's ledger has an entry for 2030-01-04, but there is no paper day file for it: .* no figure is shown\. Paper days 2 Last session 2030-01-03 *$/); assert.doesNotMatch(text, /Cumulative|equity \d|Winning|null|Damaged/);
  const gone = await performanceText([runner({ ...missingRun, paper_days: 0, last_session: null, unfinished_session: '2030-01-05' })]);
  assert.match(gone, /entry for 2030-01-04, .* no figure is shown\. A later paper day \(2030-01-05\) was started but is not finished\. *$/); assert.doesNotMatch(gone, /No paper days|Last session/);
});

test('without every day the return, drawdown and day counts are not shown, never 0', async () => {
  const partial = { ...noCurve, paper_days: 401, paper_days_truncated: true };
  const many = await performanceText([runner(partial)]);
  assert.match(many, /alpha: Return not shown, 401 paper days Paper days 401 .*Latest equity 104,000 Cumulative return Not shown Maximum drawdown Not shown Winning days Not shown Losing days Not shown Flat days Not shown/);
  assert.match(many, /Only the newest of 401 paper days was read, because there are more paper days than one answer reads\. The return, .* are not shown\./); assert.doesNotMatch(many, /\b0\b|null/);
  assert.match(await performanceText([runner({ ...partial, budget_reached: true })]), /was read, because one answer reads a limited amount of data\./);
  const unread = await performanceText([runner(leftOut)]);
  assert.match(unread, /alpha: Paper days not read This contestant has 7 completed paper days, but none was read, .*No figure is shown\. Paper days 7 Last session 2030-01-08 *$/); assert.doesNotMatch(unread, /No paper|equity \d|null/);
});

test('missing equities are not recorded, the digest is there for the owner only, and percentages are plain', async () => {
  const text = await performanceText([runner({ starting_equity: null, latest_equity: null, marked_session: null, record_digest: null })]);
  assert.match(text, /Marked in session Not recorded Starting equity Not recorded Latest equity Not recorded/); assert.doesNotMatch(text, /digest/);
  const shown = changes => Object.fromEntries(tradingPerformance(performanceAnswer([runner(changes)])).contestants[0].rows);
  for (const [value, expected] of [[-20, '-20%'], [5.004, '5%'], [1234.567, '1,234.57%'], [0.00123, '0.00123%'], [0, '0%'], [-0, '0%'], [-2e-13, '0%']]) assert.equal(shown({ cumulative_return_pct: value })['Cumulative return'], expected);
  assert.equal(shown({ max_drawdown_pct: 0 })['Maximum drawdown'], '0%');
});

test('performance titles and notes name one day in the singular and other counts in the plural', () => {
  const view = changes => tradingPerformance(performanceAnswer([runner(changes)])).contestants[0];
  assert.equal(view({ paper_days: 1, winning_days: 1, losing_days: 0, flat_days: 0 }).title, 'alpha: 4% return, 1 paper day'); assert.equal(view({ paper_days: 2, winning_days: 1, losing_days: 0 }).title, 'alpha: 4% return, 2 paper days');
  assert.match(view({ ...leftOut, paper_days: 1 }).message, /^This contestant has 1 completed paper day, but it was not read, /); assert.match(view({ ...leftOut, paper_days: 2 }).message, /^This contestant has 2 completed paper days, but none was read, /);
});

test('contestants left out, an unfinished day, synthetic prices and other seasons are noted', async () => {
  const text = await performanceText([runner({ synthetic: true, unfinished_session: '2030-01-10' })], { contestants_total: 25, contestants_truncated: true, unreadable_seasons: 1, truncated: true });
  for (const part of [/newest paper day are synthetic\./, /\(2030-01-10\) was started but is not finished\. It is not counted\./, /Showing the first 1 of 25 contestants\./, /could not be read: 1\./, /more paper seasons than were checked/]) assert.match(text, part);
});

test('performance that cannot be read or used is a plain message, and the other cards stay', async () => {
  const malformed = [null, [], { mode: 'paper' }, performanceAnswer([], {}, { mode: 'live' }), performanceAnswer([], {}, { live_execution: { status: 'enabled' } }), performanceAnswer([], {}, { posture: null }), performanceAnswer([], {}, { latest_paper_season: [] }),
    performanceAnswer([], { contestants: null }), performanceAnswer([], { contestants_total: 2 }), performanceAnswer([runner()], { contestants_total: null }), performanceAnswer([runner()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { paper_days: null }, { paper_days: 0 }, { paper_days: 8 }, { paper_days_truncated: null }, { paper_days_truncated: true }, { budget_reached: null }, { budget_reached: true }, { last_session: null }, { marked_session: 5 }, { starting_equity: '1' }, { latest_equity: {} },
      noCurve, { cumulative_return_pct: null }, { max_drawdown_pct: null }, { max_drawdown_pct: -1 }, { winning_days: null }, { winning_days: 4 }, { flat_days: 1.5 }, { ...noCurve, paper_days: 1, paper_days_truncated: true }, { ...noCurve, paper_days_truncated: true, max_drawdown_pct: 0 },
      { ...unstarted, paper_days: 1 }, { ...unstarted, paper_days_truncated: true }, { ...leftOut, paper_days: 0 }, { ...leftOut, budget_reached: false }, { ...leftOut, last_session: null },
      { missing_session: '2030-01-10' }, { ...unstarted, missing_session: '2030-01-10' }, { ...missingRun, missing_session: null }, { ...missingRun, last_session: null }, { ...missingRun, latest_equity: 104000 }, { ...missingRun, cumulative_return_pct: 20 }, { ...missingRun, paper_days_truncated: true }].map(runner)].map(item => performanceAnswer([item]))];
  for (const [answer, message] of [[refusal(404), /drawdown are unavailable: this server does not provide them\./], [refusal(409, 'trading_module_disabled'), /drawdown are unavailable\. .*not enabled/], [refusal(409, 'module_disabled_on_server'), /drawdown are unavailable\. The Trading module .*not enabled/],
    [refusal(403), /drawdown are unavailable\. .*permission/], [refusal(500), /drawdown are unavailable\./], ...malformed.map(value => [ok(value), /drawdown are unavailable\. The control plane did not return a usable record/])]) {
    const ui = await withPerformance(answer); assert.equal(performanceCard(ui), undefined, JSON.stringify(answer)); assert.match(allText(ui.$('trading-summary')), message); assert.ok(ordersCard(ui)); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last performance, marked as old, and a refusal drops it', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingPerformance: reply(performanceAnswer(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(performanceCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once');
      down = null; await refresh(); assert.ok(performanceCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(409, 'module_disabled_on_server'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(performanceCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(performanceCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(performanceCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(performanceCard(ui), undefined, 'nothing is kept across a sign-out');
});

test('a late performance answer for a former project, session or request is not shown', async () => {
  const named = name => ok(performanceAnswer([runner({ contestant: name })]));
  for (const change of [ui => { ui.state.project = { id: 'p2' }; }, ui => { ui.state.connectionId = 'two'; ui.state.epoch += 1; }, () => {}]) {
    const waiting = []; const ui = viewFixture(createTradingView, { tradingSummary: async () => ok(summary()), ...Object.fromEntries(['RiskRegime', 'PromotionReadiness', 'PaperActivity', 'RiskLimits', 'PolicyHistory', 'Exposure', 'ExecutionHealth', 'Contestants'].map(name => [`trading${name}`, async () => refusal(404)])),
      tradingPerformance: () => new Promise(resolve => waiting.push(resolve)) });
    const first = ui.view.load(); await settle(); change(ui); const second = ui.view.load(); await settle(); assert.equal(waiting.length, 2);
    waiting[1](named('current')); await second; waiting[0](named('former')); await first; await settle();
    assert.match(allText(performanceCard(ui)), /current: 4% return, 7 paper days/); assert.doesNotMatch(allText(ui.$('trading-summary')), /former/); assert.deepEqual(ui.state.errors, []);
  }
});

const GATE_NAMES = ['primary_comparison', 'coverage', 'scored_sessions', 'drawdown', 'stop_monitors', 'planned_test'];
const liveOff = { state: 'disabled', detail: 'Live promotion is disabled.' };
const gatesWith = (states = {}) => GATE_NAMES.map(gate => ({ gate, state: states[gate] ?? 'passed', detail: `Detail of ${gate}.`, value: null, required: null, recorded_at: null }));
const because = (code, effect = 'blocks', detail = `Detail of ${code}.`) => ({ effect, code, detail });
const eligible = { state: 'eligible', reasons: [], gates: gatesWith(), live_promotion: liveOff };
const held = { state: 'blocked', reasons: [because('coverage'), because('drawdown', 'unknown')], gates: gatesWith({ coverage: 'failed', drawdown: 'not_recorded' }), live_promotion: liveOff };
const undecided = { state: 'not_determined', reasons: [because('drawdown', 'unknown')], gates: gatesWith({ drawdown: 'not_recorded' }), live_promotion: liveOff };
const member = (changes = {}) => ({ contestant_id: 'c1', contestant: 'alpha', state: 'active', problem: null, problem_session: null, completed_days: 7, abandoned_days: 1, pending_days: 0, missing_days: 0, last_session: '2030-01-08', last_abandoned_session: '2030-01-03', unfinished_session: null, missing_session: null,
  last_entry_session: '2030-01-08', last_entry_at: '2030-01-08T14:00:00Z', days_verified: 8, verification_truncated: false, budget_reached: false, record_digest: 'e'.repeat(64), promotion: held, ...changes });
const dayless = { completed_days: 0, abandoned_days: 0, last_session: null, last_abandoned_session: null, days_verified: 0, record_digest: null };
const fresh = { ...dayless, state: 'waiting_on_paper_day', last_entry_session: null, last_entry_at: null };
const waitingDay = { state: 'waiting_on_paper_day', pending_days: 1, unfinished_session: '2030-01-09' };
const missingDay = { state: 'day_missing', missing_days: 2, missing_session: '2030-01-09', days_verified: 0, verification_truncated: true, record_digest: null };
const givenUp = { state: 'abandoned', last_abandoned_session: '2030-01-09' };
const unreadDays = { state: 'not_read', days_verified: 0, verification_truncated: true, budget_reached: true, record_digest: null };
const damagedMember = { state: 'damaged', problem: 'day_record_damaged', problem_session: '2030-01-04', completed_days: null, abandoned_days: null, pending_days: null, missing_days: null, last_session: null, last_abandoned_session: null, days_verified: null, record_digest: null };
/** An answer whose overall posture and counts follow from its contestants, unless `promotion` changes them. */
const contestantsAnswer = (contestants = [member()], season = {}, changes = {}, promotion = {}) => {
  const counted = name => contestants.filter(item => item?.promotion?.state === name).length; const ready = counted('eligible') > 0;
  return ordersAnswer(contestants, season, { live_approval: { state: 'none', detail: 'No live approval exists.' },
    promotion: { state: ready ? 'eligible' : 'blocked', summary: 'The plain summary. Live promotion is disabled.', reasons: ready ? [] : [because('every_contestant_blocked')],
      contestants_eligible: counted('eligible'), contestants_blocked: counted('blocked'), contestants_not_determined: counted('not_determined'), live_promotion: liveOff, ...promotion }, ...changes });
};
const contestantsCard = ui => all(ui.$('trading-summary'), node => /\btrading-contestants\b/.test(node.className ?? ''))[0];
const withContestants = answer => open({ tradingSummary: async () => ok(summary()), tradingPerformance: async () => ok(performanceAnswer()), tradingContestants: async () => answer });
const contestantsText = async (...given) => allText(contestantsCard(await withContestants(ok(contestantsAnswer(...given))))).replace(/\s+/g, ' ');

test('the contestants card is directly below the performance, labels everything and has no control', async () => {
  const ui = await withContestants(ok(contestantsAnswer())); const text = allText(contestantsCard(ui)).replace(/\s+/g, ' ');
  for (const part of [/Paper contestants & promotion readiness Paper only .*it approves nothing, and live promotion is disabled\./, /Mode Paper, with a locked Trading plan Live execution Disabled Live promotion Disabled Promotion readiness Blocked Season spring Last recorded 2030-01-03T14:00:00Z Contestants 1 Promotion by contestant 1 contestant: 0 eligible on paper record, 1 blocked, 0 not determined/,
    /The plain summary\. Live promotion is disabled\. .*Detail of every_contestant_blocked\./, /alpha: Active, 7 completed paper days\. Promotion: Blocked Completed paper days 7 Abandoned paper days 1 Pending paper days 0 Missing paper days 0 Latest completed session 2030-01-08 Latest ledger entry 2030-01-08 Ledger entry recorded 2030-01-08T14:00:00Z Paper-day files verified 8 of 8 Promotion posture Blocked Promotion gates passed 4 of 6 Live promotion Disabled Newest record digest e{64} Coverage: Detail of coverage\. Drawdown: Detail of drawdown\. *$/]) assert.match(text, part);
  assert.doesNotMatch(text, /[{}]|null|undefined|Not shown|Showing/);
  const nodes = ui.$('trading-summary').children; assert.equal(nodes.findIndex(node => node.children?.includes(contestantsCard(ui))), nodes.findIndex(node => node.children?.includes(performanceCard(ui))) + 1, 'directly below');
  assert.equal(all(contestantsCard(ui), node => ['button', 'input', 'form', 'select', 'a'].includes(node.tagName)).length, 0); assert.deepEqual(ui.state.errors, []);
  assert.equal(all(contestantsCard(ui), node => node.tagName === 'details')[0].open, true, 'a single contestant is open');
  const several = await withContestants(ok(contestantsAnswer([member(), member({ contestant: 'beta' })]))); assert.deepEqual(all(contestantsCard(several), node => node.tagName === 'details').map(node => node.open), [false, false]);
});

test('every status of a contestant is said in plain words', async () => {
  for (const [changes, part] of [
    [fresh, /alpha: Waiting on paper day, 0 completed paper days\. Promotion: Blocked No paper day is recorded for this contestant yet\. .*Latest completed session Not recorded Latest ledger entry Not recorded Ledger entry recorded Not recorded Paper-day files verified 0 of 0/],
    [waitingDay, /alpha: Waiting on paper day, 7 completed paper days\. Promotion: Blocked The paper day of 2030-01-09 was started but is not finished\. .*Pending paper days 1/],
    [missingDay, /alpha: Paper day missing, .* has an entry for 2030-01-09, but there is no paper day file for it: .*Missing paper days 2 .*No paper-day file was read, because a paper day is missing\./],
    [givenUp, /alpha: Abandoned, .* The latest paper day, 2030-01-09, was abandoned by the operator\./],
    [{ ...givenUp, pending_days: 1, unfinished_session: '2030-01-08', last_session: '2030-01-07' }, /alpha: Abandoned, .*A paper day \(2030-01-08\) was started but is not finished\./],
    [unreadDays, /alpha: Paper days not read, .* has 8 completed or abandoned paper days, but none was read, .*the condition of the files is not known\. .*Completed paper days 7/],
    [damagedMember, /alpha: Damaged record\. Promotion: Blocked The paper day of 2030-01-04 cannot be used: the day file is not a valid record .*Completed paper days Not shown Abandoned paper days Not shown Pending paper days Not shown Missing paper days Not shown Latest completed session Not shown Latest ledger entry 2030-01-08 .*Paper-day files verified Not shown/],
    [{ ...damagedMember, problem: 'day_chain_broken' }, /does not follow the paper day recorded before it/], [{ ...damagedMember, problem: 'day_folder_unreadable', problem_session: null }, /The record of paper days cannot be used: its folder cannot be read\./], [{ ...damagedMember, problem: 'some_new_problem' }, /cannot be used: some new problem\./],
  ]) { const text = await contestantsText([member(changes)]); assert.match(text, part); assert.doesNotMatch(text, /null|undefined|NaN/); }
});

test('the promotion posture stands beside the paper days, with its reasons, and never enables anything', async () => {
  const text = await contestantsText([member({ ...damagedMember, promotion: eligible }), member({ contestant: 'beta', promotion: undecided }), member({ contestant: 'gamma', promotion: eligible })]);
  for (const part of [/Promotion readiness Eligible on paper record/, /3 contestants: 2 eligible on paper record, 0 blocked, 1 not determined/, /alpha: Damaged record\. Promotion: Eligible on paper record .*Promotion gates passed 6 of 6 Live promotion Disabled .*judged by the season ledger only\. It does not mean that the paper-day files are in order\./, /beta: Active, .* Promotion: Not determined .*Drawdown: Detail of drawdown\./]) assert.match(text, part);
  assert.doesNotMatch(text.split('gamma:')[1], /It does not mean/);
  const capped = { ...eligible, state: 'blocked', reasons: [because('data_only', 'blocks', 'The module runs data only.')] };
  assert.match(await contestantsText([member({ promotion: capped })]), /Promotion: Blocked .*Promotion gates passed 6 of 6 .* The module runs data only\./);
});

test('contestants titles and notes name one day in the singular and other counts in the plural', () => {
  const view = changes => tradingContestants(contestantsAnswer([member(changes)])).contestants[0];
  const one = { completed_days: 1, abandoned_days: 0, last_abandoned_session: null, days_verified: 1 };
  assert.match(view(one).title, /^alpha: Active, 1 completed paper day\. /); assert.match(view({ ...one, completed_days: 2, days_verified: 2 }).title, /, 2 completed paper days\. /);
  assert.match(view({ ...one, ...unreadDays }).message, /^This contestant has 1 completed or abandoned paper day, but it was not read, /);
  assert.deepEqual(view({ days_verified: 1, verification_truncated: true, budget_reached: true }).notes, ['Only the newest 1 of 8 completed or abandoned paper days was read and verified, because one answer reads a limited amount of data.']);
  assert.deepEqual(view({ days_verified: 2, verification_truncated: true }).notes, ['Only the newest 2 of 8 completed or abandoned paper days were read and verified, because there are more paper days than one answer reads.']);
  assert.equal(view({ record_digest: null }).rows.some(([label]) => /digest/.test(label)), false, 'for the owner only');
});

test('a season without contestants to show says why and keeps the reasons', async () => {
  const none = { contestants_eligible: null, contestants_blocked: null, contestants_not_determined: null };
  for (const [state, problem, message] of [['no_paper_runs', null, /No paper run is recorded/], ['data_not_configured', null, /not set up yet/], ['config_invalid', null, /cannot be used/], ['not_installed', 'tessera-trading-tournament', /\(tessera-trading-tournament\)\./], ['refused', 'ledger_tampered', /not shown \(ledger_tampered\)/], ['other', null, /unrecognised state/]]) {
    const text = await contestantsText([], { state, problem, season_id: null, contestants_total: null }, {}, { ...none, reasons: [because(state)] });
    assert.match(text, message); assert.match(text, /Live execution Disabled Live promotion Disabled Promotion readiness Blocked/); assert.match(text, new RegExp(`Detail of ${state}\\.`)); assert.doesNotMatch(text, /Contestants \d|contestants:|\b0\b|null/);
  }
  assert.match(await contestantsText([]), /No contestant has joined this season yet\./);
  const notes = await contestantsText([member()], { contestants_total: 25, contestants_truncated: true, unreadable_seasons: 1, truncated: true }, {}, { contestants_blocked: 25 });
  for (const part of [/Showing the first 1 of 25 contestants\./, /could not be read: 1\./, /more paper seasons than were checked/]) assert.match(notes, part);
});

test('contestants that cannot be read or used are a plain message, and the other cards stay', async () => {
  const posture = (base, changes) => ({ promotion: { ...base, ...changes } });
  const malformed = [null, [], { mode: 'paper' }, contestantsAnswer([], {}, { mode: 'live' }), contestantsAnswer([], {}, { live_execution: { status: 'enabled' } }), contestantsAnswer([], {}, { live_approval: null }), contestantsAnswer([], {}, { live_approval: { state: 'granted' } }), contestantsAnswer([], {}, { posture: null }), contestantsAnswer([], {}, { promotion: null }), contestantsAnswer([], {}, { latest_paper_season: [] }),
    ...[{ state: 'other' }, { state: 'constructor' }, { summary: null }, { live_promotion: null }, { live_promotion: { state: 'enabled' } }, { reasons: null }, { reasons: [] }, { reasons: [null] }, { reasons: [because('x', 'other')] }, { reasons: [because('x', 'unknown')] }, { state: 'not_determined' }, { state: 'eligible', reasons: [] },
      { contestants_blocked: null }, { contestants_blocked: '1' }, { contestants_blocked: 2 }, { contestants_blocked: 0, contestants_not_determined: 1 }].map(changes => contestantsAnswer([member()], {}, {}, changes)),
    contestantsAnswer([member({ promotion: eligible })], {}, { posture: { state: 'data_only' } }), contestantsAnswer([member({ promotion: eligible })], { unreadable_seasons: 1 }), contestantsAnswer([member({ promotion: eligible })], { truncated: true }),
    contestantsAnswer([], { contestants: null }), contestantsAnswer([], { contestants_total: 2 }, {}, { contestants_blocked: 2 }), contestantsAnswer([member()], { contestants_total: null }), contestantsAnswer([member()], { contestants_total: 0 }),
    ...[null, 'x', ...[{ state: 'other' }, { state: 'constructor' }, { completed_days: null }, { completed_days: '7' }, { completed_days: 1.5 }, { completed_days: -1 }, { abandoned_days: null }, { pending_days: null }, { missing_days: null }, { pending_days: 1 }, { missing_days: 1, missing_session: '2030-01-09' }, { last_session: null }, { last_session: 5 }, { last_entry_at: 5 }, { record_digest: 5 },
      { days_verified: null }, { days_verified: 9 }, { days_verified: 7 }, { days_verified: 0, verification_truncated: true, budget_reached: true }, { verification_truncated: null }, { verification_truncated: true }, { budget_reached: null }, { budget_reached: true },
      { ...dayless }, { ...waitingDay, pending_days: 0, unfinished_session: null }, { ...missingDay, missing_days: 0, missing_session: null }, { ...missingDay, missing_session: null }, { ...givenUp, abandoned_days: 0, last_abandoned_session: null, days_verified: 7 }, { ...unreadDays, budget_reached: false }, { ...damagedMember, completed_days: 0 }, { ...damagedMember, last_session: '2030-01-08' },
      { promotion: null }, posture(held, { state: 'eligible' }), posture(held, { state: 'not_determined' }), posture(held, { live_promotion: { state: 'enabled' } }), posture(held, { reasons: [] }), posture(held, { gates: null }), posture(held, { gates: held.gates.slice(1) }), posture(held, { gates: [...held.gates.slice(1), held.gates[1]] }), posture(held, { gates: gatesWith({ coverage: 'other' }) }), posture(eligible, { gates: gatesWith({ drawdown: 'not_recorded' }) })].map(member)].map(item => contestantsAnswer([item]))];
  for (const [answer, message] of [[refusal(404), /readiness are unavailable: this server does not provide them\./], [refusal(409, 'trading_module_disabled'), /readiness are unavailable\. .*not enabled/], [refusal(409, 'module_disabled_on_server'), /readiness are unavailable\. The Trading module .*not enabled/],
    [refusal(403), /readiness are unavailable\. .*permission/], [refusal(500), /readiness are unavailable\./], ...malformed.map(value => [ok(value), /readiness are unavailable\. The control plane did not return a usable record/])]) {
    const ui = await withContestants(answer); assert.equal(contestantsCard(ui), undefined, JSON.stringify(answer)); assert.match(allText(ui.$('trading-summary')), message); assert.ok(performanceCard(ui)); assert.deepEqual(ui.state.errors, []);
  }
});

test('a transient failure keeps the last contestants, marked as old, and a refusal drops them', async () => {
  let down = null; let everything = false; const reply = (value, always) => async () => { if (down && (always || everything)) return down(); return ok(value); };
  const ui = await open({ tradingSummary: reply(summary()), tradingContestants: reply(contestantsAnswer(), true) });
  const refresh = () => ui.click(ui.$('trading-overview-refresh')); const text = () => allText(ui.$('trading-summary')); const stale = /The record below may be out of date/g;
  for (everything of [false, true]) { // Only this read fails, then every overview read does.
    for (const failure of [() => refusal(503), () => refusal(408), () => refusal(429), () => refusal(null), () => { throw new Error('offline'); }]) {
      down = failure; await refresh(); await refresh(); assert.ok(contestantsCard(ui)); assert.equal(text().match(stale)?.length, 1, 'said once');
      down = null; await refresh(); assert.ok(contestantsCard(ui)); assert.doesNotMatch(text(), stale);
    }
    for (const failure of [refusal(409, 'trading_module_disabled'), refusal(409, 'module_disabled_on_server'), refusal(404), refusal(403), refusal(401), ok(null)]) {
      down = () => failure; await refresh(); assert.equal(contestantsCard(ui), undefined, JSON.stringify(failure)); assert.doesNotMatch(text(), stale);
      down = () => refusal(503); await refresh(); assert.equal(contestantsCard(ui), undefined, 'a dropped record does not come back');
      down = null; await refresh(); assert.ok(contestantsCard(ui));
    }
  }
  ui.view.clear(); down = () => refusal(503); everything = false; await ui.view.load(); assert.equal(contestantsCard(ui), undefined, 'nothing is kept across a sign-out');
});

test('a late contestants answer for a former project, session or request is not shown', async () => {
  const named = name => ok(contestantsAnswer([member({ contestant: name })]));
  for (const change of [ui => { ui.state.project = { id: 'p2' }; }, ui => { ui.state.connectionId = 'two'; ui.state.epoch += 1; }, () => {}]) {
    const waiting = []; const ui = viewFixture(createTradingView, { tradingSummary: async () => ok(summary()), ...Object.fromEntries(['RiskRegime', 'PromotionReadiness', 'PaperActivity', 'RiskLimits', 'PolicyHistory', 'Exposure', 'ExecutionHealth', 'Performance'].map(name => [`trading${name}`, async () => refusal(404)])),
      tradingContestants: () => new Promise(resolve => waiting.push(resolve)) });
    const first = ui.view.load(); await settle(); change(ui); const second = ui.view.load(); await settle(); assert.equal(waiting.length, 2);
    waiting[1](named('current')); await second; waiting[0](named('former')); await first; await settle();
    assert.match(allText(contestantsCard(ui)), /current: Active, 7 completed paper days/); assert.doesNotMatch(allText(ui.$('trading-summary')), /former/); assert.deepEqual(ui.state.errors, []);
  }
});
