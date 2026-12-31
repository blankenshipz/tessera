import assert from 'node:assert/strict';
import { test } from 'node:test';
import contract from '../ipc-contract.cjs';
import { ConnectionError } from '../connection.mjs';
import { safeIpcError, validateInboxArguments, validateSender, validateTradingArguments } from '../ipc-policy.mjs';

test('only the main frame of the owned application window can invoke privileged methods', () => {
  const frame = { url: 'tessera://app/index.html' };
  const contents = { mainFrame: frame };
  const window = { webContents: contents };
  validateSender({ sender: contents, senderFrame: frame }, window);
  assert.throws(() => validateSender({ sender: {}, senderFrame: frame }, window));
  assert.throws(() => validateSender({ sender: contents, senderFrame: { url: frame.url } }, window));
  frame.url = 'https://example.test/';
  assert.throws(() => validateSender({ sender: contents, senderFrame: frame }, window));
  assert.throws(() => validateSender({ sender: contents, senderFrame: frame }, null));
});

test('filesystem errors keep their code but never a local path', () => {
  for (const code of ['EACCES', 'ENOENT', 'ELOOP']) {
    const raw = Object.assign(new Error(`${code}: failed, open '/home/example/secret.header'`), { code, path: '/home/example/secret.header' });
    const safe = safeIpcError(raw);
    assert.equal(safe.message, `The file could not be read or written (${code}). Check its permissions and location, then try again.`);
    assert.doesNotMatch(`${safe.stack} ${JSON.stringify(safe)}`, /example|secret\.header/);
    assert.equal(safe.cause, undefined);
  }
});

test('application errors pass through unchanged', () => {
  for (const error of [new Error('Select a private, owner-readable regular credential header file (chmod 600).'),
    new ConnectionError('Control request failed (403).'),
    Object.assign(new Error('Choose a kubeconfig again.'), { code: 'invalid' })]) {
    assert.equal(safeIpcError(error), error);
  }
  assert.equal(safeIpcError(undefined), undefined);
});

test('every Trading operation has an argument rule, and other methods are left alone', () => {
  const huge = Array(9).fill('x');
  for (const method of contract.rendererMethods.filter(name => name.startsWith('trading'))) {
    assert.throws(() => validateTradingArguments(method, huge), /Unsupported Trading request/, method);
  }
  assert.throws(() => validateTradingArguments('tradingRequest', []), /Unsupported Trading request/);
  assert.throws(() => validateTradingArguments('tradingconstructor', []), /Unsupported Trading request/);
  validateTradingArguments('projects', huge);
});

test('Trading arguments are checked before dispatch', () => {
  const proposal = `smp_${'0'.repeat(32)}`; const security = `sm_${'0'.repeat(16)}`; const item = `rv_${'0'.repeat(16)}`;
  const digest = 'a'.repeat(64); const at = '2026-01-02T03:04:05Z'; const decision = { expected_digest: digest };
  for (const [method, ...args] of [['tradingSummary'], ['tradingPreview'], ['tradingPreview', { scenario: 'baseline', limit: 100, offset: 0 }],
    ['tradingInspectStress', { limit: 1 }], ['tradingInspectTournamentRankings', 'season-1'], ['tradingSecmasterAudit'], ['tradingSecmasterAudit', at],
    ['tradingSecmasterProposals', 'build'], ['tradingSecmasterUniverse', '2028-02-29'], ['tradingSecmasterResolve', 'BRK.B', '2026-01-02', at],
    ['tradingSecmasterFinalReturn', security, { policyRef: `base@${digest}` }], ['tradingRunBuild', proposal, decision, 'key'],
    ['tradingResolveReviewItem', item, { values: { final_price: 0 }, rationale: 'r' }, 'key']]) validateTradingArguments(method, args);
  for (const [method, ...args] of [
    ['tradingSummary', { mode: 'live' }], ['tradingPreview', { mode: 'live' }], ['tradingPreview', { scenario: '../x' }], ['tradingPreview', { limit: 101 }],
    ['tradingInspectStress', { limit: 0 }], ['tradingInspectStress', { offset: -1 }], ['tradingInspectStress', { limit: '5' }], ['tradingInspectStress', { path: '/x' }],
    ['tradingInspectTournamentRankings'], ['tradingInspectTournamentRankings', '..'], ['tradingInspectTournamentRankings', 'Season'], ['tradingInspectTournamentRankings', 'a/b'],
    ['tradingInspectTournamentRankings', 'season\n'], ['tradingSecmasterStatus', at], ['tradingSecmasterAudit', '2026-01-02'], ['tradingSecmasterAudit', '2026-02-30T00:00:00Z'],
    ['tradingSecmasterAudit', '2026-01-02T25:00:00Z'], ['tradingSecmasterProposals', 'order'], ['tradingSecmasterProposal', 'smp_1'], ['tradingSecmasterUniverse'],
    ['tradingSecmasterUniverse', '2026-02-29'], ['tradingSecmasterUniverse', '2026-13-01'], ['tradingSecmasterResolve', 'A B', '2026-01-02'], ['tradingSecmasterSecurity', proposal],
    ['tradingSecmasterFinalReturn', security, { policyRef: 'base' }], ['tradingSecmasterFinalReturn', security, { acceptAssumed: true }],
    ['tradingRunBuild', item, decision, 'key'], ['tradingRunBuild', proposal, {}, 'key'], ['tradingRunBuild', proposal, null, 'key'],
    ['tradingApprovePolicy', proposal, { ...decision, force: true }, 'key'], ['tradingRejectProposal', proposal, { ...decision, rationale: ' ' }, 'key'],
    ['tradingRejectProposal', proposal, { ...decision, rationale: 'x'.repeat(501) }, 'key'], ['tradingResolveReviewItem', proposal, { values: { accepted: true }, rationale: 'r' }, 'key'],
    ['tradingResolveReviewItem', item, { values: {}, rationale: 'r' }, 'key'], ['tradingResolveReviewItem', item, { values: { accepted: true } }, 'key'],
    ['tradingResolveReviewItem', item, { values: { exchange_ratio: 0 }, rationale: 'r' }, 'key'], ['tradingResolveReviewItem', item, { values: { cash_per_share: NaN }, rationale: 'r' }, 'key'],
    ['tradingResolveReviewItem', item, { values: { other: 1 }, rationale: 'r' }, 'key']]) {
    assert.throws(() => validateTradingArguments(method, args), `${method} ${JSON.stringify(args)}`);
  }
});

test('every inbox and involvement operation has an argument rule, checked before dispatch', () => {
  const item = 'campaign_approval:camp_1'; const decision = { action: 'approve', subject_digest: 'd', expected_revision: 0 };
  const level = { level: 'escalation', reason: 'why', scope_kind: 'project', expected_revision: 0 };
  for (const method of contract.rendererMethods.filter(name => /inbox|involvement/i.test(name))) {
    assert.throws(() => validateInboxArguments(method, Array(9).fill('x')), /Unsupported inbox request/, method);
  }
  validateInboxArguments('projects', Array(9).fill('x'));
  for (const [method, ...args] of [['ownerInbox', null], ['ownerInbox', 'p1', { kind: null, includeSnoozed: true, cursor: 'YWJj_-==', limit: 200 }],
    ['decideInboxItem', 'agent_question:p1~run:1~q.1', { ...decision, message: 'yes', agent: 'chem' }, 'key'], ['acknowledgeInboxItem', item, 'key'],
    ['snoozeInboxItem', item, { snoozed_until: '2027-01-01T00:00:00.000Z' }, 'key'], ['involvement', 'p1', { campaignId: 'camp_1', agent: null }],
    ['setInvolvement', 'p1', level, 'key'], ['setInvolvement', 'p1', { ...level, scope_kind: 'agent', scope_id: 'chem' }, 'key']]) validateInboxArguments(method, args);
  for (const [method, ...args] of [['ownerInbox'], ['ownerInbox', '../me'], ['ownerInbox', 'p1', { limit: 201 }], ['ownerInbox', 'p1', { cursor: 'a&b' }],
    ['ownerInbox', 'p1', { includeSnoozed: 'yes' }], ['ownerInbox', 'p1', { path: '/x' }], ['decideInboxItem', '..', decision, 'key'], ['decideInboxItem', 'a:b/c', decision, 'key'],
    ['decideInboxItem', item, { ...decision, expected_revision: undefined }, 'key'], ['decideInboxItem', item, { ...decision, subject_digest: '' }, 'key'],
    ['decideInboxItem', item, { ...decision, options: {} }, 'key'], ['decideInboxItem', item, { ...decision, message: ' ' }, 'key'], ['decideInboxItem', item, null, 'key'],
    ['snoozeInboxItem', item, { snoozed_until: 'tomorrow' }, 'key'], ['involvement', null], ['involvement', 'p1', { agent: 'Upper' }],
    ['setInvolvement', 'p1', { ...level, level: 'root' }, 'key'], ['setInvolvement', 'p1', { ...level, reason: '' }, 'key'],
    ['setInvolvement', 'p1', { ...level, scope_id: 'p2' }, 'key'], ['setInvolvement', 'p1', { ...level, scope_kind: 'campaign' }, 'key'],
    ['setInvolvement', 'p1', { ...level, expected_revision: undefined }, 'key']]) {
    assert.throws(() => validateInboxArguments(method, args), `${method} ${JSON.stringify(args)}`);
  }
});
