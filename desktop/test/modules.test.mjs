import assert from 'node:assert/strict';
import { test } from 'node:test';
import { categoryLabels, experimentVersionPreview, fieldsFromSchema, impactLines, moduleConfigText, moduleStatusLabel, proposalPreview, valuesFromForm } from '../modules.mjs';

test('fieldsFromSchema renders text, number, checkbox and secret-ref fields', () => {
  const fields = fieldsFromSchema({
    type: 'object',
    required: ['name'],
    properties: {
      name: { type: 'string', default: 'alpha', description: 'Account name' },
      size: { type: 'integer', default: 2 },
      enabled: { type: 'boolean', default: true },
      token: { type: 'string', format: 'secret-ref' },
    },
  });
  assert.deepEqual(fields.map(field => field.name), ['name', 'size', 'enabled', 'token']);
  assert.equal(fields[0].type, 'text');
  assert.equal(fields[1].type, 'number');
  assert.equal(fields[2].type, 'checkbox');
  assert.equal(fields[3].secretRef, true);
  assert.equal(fields[0].required, true);
});

test('valuesFromForm fills typed values and skips empty optionals', () => {
  const fields = fieldsFromSchema({
    properties: {
      name: { type: 'string' },
      size: { type: 'number' },
      flag: { type: 'boolean' },
      note: { type: 'string' },
    },
  });
  const form = new Map([['name', 'beta'], ['size', '3'], ['flag', 'on']]);
  form.get = Map.prototype.get;
  const values = valuesFromForm(fields, form);
  assert.deepEqual(values, { name: 'beta', size: 3, flag: true });
});

test('an empty trading schema yields no fields and a disabled status label', () => {
  assert.deepEqual(fieldsFromSchema({ type: 'object', properties: {} }), []);
  assert.equal(moduleStatusLabel({ installed: true, enabled: false, active: false }), 'installed, disabled');
  assert.equal(moduleStatusLabel({ installed: true, enabled: true, active: true }), 'enabled');
});

test('object, array and enum config fields get JSON and select inputs (L-10)', () => {
  const fields = fieldsFromSchema({
    $defs: { Vendor: { type: 'object', properties: { region: { type: 'string' } } }, Mode: { enum: ['fast', 'slow'], type: 'string' } },
    properties: {
      vendor: { $ref: '#/$defs/Vendor' },
      symbols: { type: 'array', items: { type: 'string' } },
      mode: { $ref: '#/$defs/Mode' },
      optional_mode: { anyOf: [{ $ref: '#/$defs/Mode' }, { type: 'null' }], default: null },
      api_key: { anyOf: [{ type: 'string', pattern: '^x$' }, { type: 'null' }] },
    },
  });
  const byName = Object.fromEntries(fields.map(field => [field.name, field]));
  assert.equal(byName.vendor.type, 'json');
  assert.equal(byName.symbols.type, 'json');
  assert.equal(byName.mode.type, 'select');
  assert.deepEqual(byName.mode.options, ['fast', 'slow']);
  assert.equal(byName.optional_mode.type, 'select');
  assert.equal(byName.api_key.secretRef, true);
  const form = new Map([['vendor', '{"region":"us"}'], ['symbols', '["A","B"]'], ['mode', 'slow']]);
  assert.deepEqual(valuesFromForm(fields, form), { vendor: { region: 'us' }, symbols: ['A', 'B'], mode: 'slow' });
  assert.throws(() => valuesFromForm(fields, new Map([['vendor', '{bad']])), /Invalid JSON/);
  assert.throws(() => valuesFromForm(fields, new Map([['mode', 'other']])), /Invalid choice/);
});

test('the approve card shows config, proposer and revision and blocks stale proposals (M-10)', () => {
  const item = { module_id: 'tessera.trading', state: { revision: 2, config: { a: 1 } } };
  const proposal = {
    id: 'p', action: 'configure', module_id: 'tessera.trading', created_by: 'principal_agent',
    expected_revision: 2, config: { a: 2 }, module_digest: 'd'.repeat(64),
  };
  const preview = proposalPreview(proposal, item, 'principal_owner');
  const text = preview.lines.join('\n');
  assert.match(text, /Proposed by: principal_agent/);
  assert.match(text, /Current config: \{"a":1\}/);
  assert.match(text, /Proposed config: \{"a":2\}/);
  assert.match(text, /current is 2/);
  assert.equal(preview.canApprove, true);
  const stale = proposalPreview({ ...proposal, expected_revision: 1 }, item, 'principal_owner');
  assert.equal(stale.canApprove, false);
  const own = proposalPreview(proposal, item, 'principal_agent');
  assert.equal(own.ownProposal, true);
  assert.match(own.lines.join('\n'), /\(you\)/);
});

test('a withheld config is shown as visible to the owner only, never as empty', () => {
  assert.equal(moduleConfigText({ config: {} }), '{}');
  assert.equal(moduleConfigText({ config: {}, config_withheld: true }), 'visible to the owner only');
  assert.equal(moduleConfigText({ config: { mode: 'data_only' }, config_withheld: true }), '{"mode":"data_only"} (other settings are visible to the owner only)');
  const withheld = { revision: 1, config: {}, config_withheld: true };
  const { lines } = proposalPreview({ ...withheld, action: 'configure', module_id: 'tessera.trading', expected_revision: 1 }, { state: withheld }, 'person');
  assert.ok(lines.includes('Current config: visible to the owner only'));
  assert.ok(lines.includes('Proposed config: visible to the owner only'));
});

test('category display names are shown (L-5)', () => {
  assert.deepEqual(
    categoryLabels({ metric_categories: [{ name: 'trading.rank_ic', display_name: 'Rank IC', unit: 'correlation' }] }),
    ['Rank IC (trading.rank_ic, correlation)'],
  );
  assert.equal(moduleStatusLabel({ installed: false, enabled: true }), 'not installed (still enabled)');
});

test('renderer.mjs carries identical copies of every helper', async () => {
  const { readFile } = await import('node:fs/promises');
  const here = new URL('..', import.meta.url);
  const module = await readFile(new URL('modules.mjs', here), 'utf8');
  const renderer = await readFile(new URL('renderer.mjs', here), 'utf8');
  const body = (text, name) => {
    const start = text.indexOf(`function ${name}(`);
    assert.ok(start >= 0, `${name} missing`);
    const end = text.indexOf('\n}\n', start);
    return text.slice(start, end + 2);
  };
  for (const name of ['fieldsFromSchema', 'valuesFromForm', 'moduleStatusLabel', 'moduleConfigText', 'proposalPreview', 'categoryLabels', 'impactLines', 'experimentVersionPreview']) {
    assert.equal(body(renderer, name), body(module, name), `${name} drifted`);
  }
});

test('proposal and experiment previews show what a change would stop (review 2, H-8)', () => {
  const impact = { stops_campaigns: 1, stops_standing_approvals: 0, campaigns: [{ campaign_id: 'camp_1', status: 'running', stops: true }] };
  const preview = proposalPreview({ action: 'disable', module_id: 'tessera.trading', created_by: 'agent', expected_revision: 1, impact },
    { state: { revision: 1, config: {} } }, 'human');
  assert.equal(preview.stopsCampaigns, 1);
  assert.ok(preview.lines.some(line => line.includes('camp_1 (running)')));
  assert.deepEqual(impactLines({ stops_campaigns: 0, stops_standing_approvals: 0 }), ['Impact: stops no running campaigns or standing approvals.']);
  assert.equal(moduleStatusLabel({ installed: true, enabled: true, active: false, activation_problem: 'experiment_superseded' }), 'enabled, not active (experiment_superseded)');
  const experiment = { id: 'rexp_1', type: 'plan', state: 'locked', current_version: 1, current_content_digest: 'old',
    module_refs: [{ module_id: 'tessera.trading', enabled: true, content_digest: 'old', impact: { stops_campaigns: 2, stops_standing_approvals: 1 } }] };
  const lock = experimentVersionPreview(experiment, { version: 2, created_by: 'agent', status: 'proposed', content_digest: 'new' });
  assert.equal(lock.stopsCampaigns, 3);
  assert.equal(lock.canDecide, true);
  assert.ok(lock.lines.some(line => line.includes('Locking supersedes its plan')));
  const done = experimentVersionPreview({ ...experiment, module_refs: [] }, { version: 1, created_by: 'agent', status: 'locked', content_digest: 'old' });
  assert.equal(done.stopsCampaigns, 0);
  assert.equal(done.canDecide, false);
});
