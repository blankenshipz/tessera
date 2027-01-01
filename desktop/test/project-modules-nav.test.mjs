import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import { createCampaignsView } from '../campaigns.mjs';
import { createAgentsView } from '../agents.mjs';
import { createHealthView } from '../health.mjs';
import { createInboxPanel } from '../inbox.mjs';
import { createProjectGlance } from '../project-glance.mjs';
import { ControlConnection } from '../connection.mjs';
import { createTradingView } from '../trading.mjs';
import { createLastProject } from '../last-project.mjs';
import * as rules from '../project-create.mjs';
import * as planTerms from '../plan-terms.mjs';
import * as mcpConnectors from '../mcp-connectors.mjs';
import { proxiedMethods } from '../../web/bridge-methods.mjs';

const { NOT_ENABLED, NOT_INSTALLED, projectModuleRows, projectUsesTrading } = rules;
const read = name => readFileSync(new URL(`../${name}`, import.meta.url), 'utf8');
const html = read('index.html');
const module = (module_id, state = {}) => ({ module_id, installed: true, enabled: true, revision: 1, ...state });
const trading = module('tessera.trading');
/** A refused module read as Desktop's bridge returns it, and as Remote Web's bridge throws it. The words name no status. */
const REFUSAL = 'This list is refused.';
const refusals = { desktop: status => ({ ok: false, status, message: REFUSAL }),
  web: status => { throw Object.assign(new Error(REFUSAL), { httpStatus: status }); } };

test('a project uses Trading only when its own module list says so', () => {
  assert.equal(projectUsesTrading({ modules: [trading] }), true);
  for (const reply of [{ modules: [module('tessera.robotics')] }, { modules: [] }, {}, null, { modules: [null] }]) assert.equal(projectUsesTrading(reply), false);
});

test('rows cover the installed modules and any other the project still uses', () => {
  const server = { modules: [trading, module('tessera.robotics', { enabled: false }), module('tessera.worldsim', { installed: false })] };
  const used = { modules: [module('tessera.robotics', { enabled: false, revision: 3 }), module('tessera.materials', { installed: false })] };
  assert.deepEqual(projectModuleRows(server, used).map(row => [row.label, row.active, row.available, row.note, row.revision]), [
    ['Trading', false, true, '', null], ['Robotics', true, false, NOT_ENABLED, 3], ['Materials science', true, false, NOT_INSTALLED, 1]]);
  assert.deepEqual(projectModuleRows(null, { modules: [trading] }).map(row => [row.label, row.active]), [['Trading', true]]);
  assert.deepEqual(projectModuleRows(null, null), []);
});

test('the project entry is in the Workspace group and the controls are reachable on Desktop and Remote Web', () => {
  const start = html.indexOf('<nav id="workspace-navigation"'); const group = html.slice(start, html.indexOf('</nav>', start));
  assert.match(group, /<button id="view-project-trading" type="button" hidden>Trading<\/button>/);
  assert.match(html, /<button id="project-domain-modules" type="button" hidden>Domain modules<\/button>/);
  assert.match(html, /Removing a module hides it from this project\. Its campaigns, studies and results are kept\./);
  for (const name of ['listProjectModules', 'activateProjectModule', 'deactivateProjectModule']) assert.ok(proxiedMethods.includes(name), name);
});

// Run the whole renderer against a small document.
class Element {
  constructor(tagName = '') { Object.assign(this, { tagName, children: [], listeners: {}, dataset: {}, fields: {}, attributes: {}, hidden: false, disabled: false, textContent: '', value: '', isConnected: true }); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  contains(node) { return this === node || this.children.some(child => child.contains?.(node)); }
  focus() {}
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  querySelector() { return this.submit ??= new Element(); }
  reset() { this.fields = {}; }
  showModal() { this.open = true; }
  close() { this.open = false; this.listeners.close?.(); }
}
const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve)); };
const summary = { mode: 'paper', health: 'ok', issues: [], packages: [], plugins: [], vendor_data: { config: 'configured', sources: [] }, posture: {}, kill_switch: {}, live_execution: {}, generated_at: 'now' };

async function open(overrides = {}, { role = 'human' } = {}) {
  const nodes = new Map(); const get = id => { if (!nodes.has(id)) nodes.set(id, Object.assign(new Element(), { id })); return nodes.get(id); };
  const dialogs = [...html.matchAll(/<dialog id="([^"]+)"/g)].map(match => get(match[1]));
  const panels = [...html.matchAll(/data-workspace-view="([^"]+)"/g)].map(match => { const panel = get(`panel-${match[1]}`); panel.dataset.workspaceView = match[1]; return panel; });
  const connection = { id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role, kind: 'human_session' };
  let keys = 0; const empty = name => async () => ({ [name]: [] });
  const api = { status: async () => connection, connect: async () => connection, commandId: async () => `key-${++keys}`,
    recovery: async () => ({ state: 'active', recovery_hold: false }), projects: empty('projects'), studySelection: async () => {},
    tasks: empty('tasks'), workers: empty('workers'), artifacts: empty('artifacts'), threads: empty('threads'), decisions: empty('decisions'),
    experiments: empty('experiments'), remoteWorkflows: empty('remote_workflows'), studies: empty('studies'), labbook: empty('events'),
    astraConversation: async () => ({ conversation: null, messages: [] }), astraProposals: empty('proposals'), explainStatusTurns: empty('turns'),
    coordinatorConsumerStatus: async () => ({ availability: 'available', health: 'healthy', freshness: 'fresh', credential_status: 'active', credential_expires_at: null, heartbeat_at: '2026-01-01T00:00:00Z', last_outcome: 'idle', observed_consumers: 1, provider_disabled: true, provider_enabled: false }),
    listModules: async () => ({ modules: [trading] }), tradingSummary: async () => ({ ok: true, value: summary }), tradingRiskRegime: async () => ({ ok: false, status: 404, code: null }), tradingPromotionReadiness: async () => ({ ok: false, status: 404, code: null }), tradingPaperActivity: async () => ({ ok: false, status: 404, code: null }), tradingRiskLimits: async () => ({ ok: false, status: 404, code: null }), tradingPolicyHistory: async () => ({ ok: false, status: 404, code: null }), tradingExposure: async () => ({ ok: false, status: 404, code: null }), tradingExecutionHealth: async () => ({ ok: false, status: 404, code: null }), tradingPerformance: async () => ({ ok: false, status: 404, code: null }), tradingContestants: async () => ({ ok: false, status: 404, code: null }),
    listProjectModules: async (_id, projectId) => ({ modules: projectId === 'with' ? [trading] : [] }), ...overrides };
  const context = vm.createContext({ window: { tessera: api }, ...rules, ...planTerms, ...mcpConnectors, createCampaignsView, createAgentsView, createHealthView, createInboxPanel, createProjectGlance, createTradingView,
    createLastProject: () => createLastProject(() => undefined), atob, TextDecoder, Uint8Array,
    FormData: class { constructor(form) { this.fields = { ...form.fields }; } get(name) { return this.fields[name]; } },
    document: { activeElement: null, getElementById: get, createElement: tag => new Element(tag), createComment: () => ({ remove() {} }),
      querySelector: () => get('skip-link'), querySelectorAll: selector => selector === 'dialog' ? dialogs : selector === 'dialog[open]' ? dialogs.filter(dialog => dialog.open)
        : selector === '[data-workspace-view]' ? panels : [] } });
  vm.runInContext(`${read('renderer.mjs').replace(/^import .*;\n/gm, '')}\nglobalThis.hooks = { selectProject, applyConnectionHealth };`, context);
  await flush();
  Object.assign(get('connection-form').fields, { name: 'Fixture', endpoint: connection.endpoint });
  get('connection-form').listeners.submit({ target: get('connection-form'), preventDefault() {} }); await flush();
  const click = async id => { get(id).listeners.click(); await flush(); };
  return { get, api, click, select: async id => { await context.hooks.selectProject({ id, name: id }); await flush(); },
    health: health => context.hooks.applyConnectionHealth({ ...connection, health }),
    pick: id => context.hooks.selectProject({ id, name: id }),
    current: id => get(id).attributes['aria-current'] === 'page',
    rows: () => get('project-modules-rows').children.map(row => ({ text: row.children.map(node => node.textContent), button: row.children.find(node => node.tagName === 'button') })) };
}

test('the project Trading entry follows the selected project and marks where the view was opened', async () => {
  const ui = await open();
  assert.equal(ui.get('view-project-trading').hidden, true); assert.equal(ui.get('project-domain-modules').hidden, true);
  await ui.select('without');
  assert.equal(ui.get('view-project-trading').hidden, true); assert.equal(ui.get('view-trading').hidden, false);
  await ui.click('view-trading'); assert.ok(ui.current('view-trading')); assert.equal(ui.get('panel-trading').hidden, false);
  await ui.select('with');
  assert.equal(ui.get('view-project-trading').hidden, false);
  await ui.click('server-shared-data'); assert.ok(ui.current('view-trading')); assert.equal(ui.get('trading-panel-data').hidden, false);
  await ui.click('view-project-trading');
  assert.ok(ui.current('view-project-trading')); assert.ok(!ui.current('view-trading'));
  assert.equal(ui.get('trading-project-note').hidden, false); assert.equal(ui.get('trading-panel-overview').hidden, false);
  await ui.click('view-trading');
  assert.ok(ui.current('view-trading')); assert.ok(!ui.current('view-project-trading')); assert.equal(ui.get('trading-project-note').hidden, true);
});

test('the project entry stays hidden when Trading is off on the server or the project list cannot be read', async () => {
  const off = await open({ listModules: async () => ({ modules: [module('tessera.trading', { enabled: false })] }) });
  await off.select('with'); assert.equal(off.get('view-project-trading').hidden, true);
  const failed = await open({ listProjectModules: async () => { throw new Error('Control request failed (500).'); } });
  await failed.select('with');
  assert.equal(failed.get('view-project-trading').hidden, true); assert.equal(failed.get('notice').textContent, '');
});

test('a module list answered after the project changed is dropped', async () => {
  let answer; const ui = await open({ listProjectModules: (_id, projectId) => projectId === 'with' ? new Promise(resolve => { answer = resolve; }) : Promise.resolve({ modules: [] }) });
  void ui.pick('with'); await flush(); await ui.select('without');
  answer({ modules: [trading] }); await flush();
  assert.equal(ui.get('view-project-trading').hidden, true);
});

test('removing and adding a module updates the dialog, the navigation and the open view', async () => {
  let used = [trading]; const calls = [];
  const ui = await open({ listProjectModules: async () => ({ modules: used }),
    deactivateProjectModule: async (...args) => { calls.push(['remove', ...args]); used = []; return {}; },
    activateProjectModule: async (...args) => { calls.push(['add', ...args]); used = [trading]; return {}; } });
  await ui.select('p1'); await ui.click('view-project-trading'); await ui.click('project-domain-modules');
  assert.equal(ui.get('project-modules-dialog').open, true);
  assert.equal(ui.rows()[0].button.textContent, 'Remove from project');
  ui.rows()[0].button.listeners.click(); await flush();
  assert.equal(ui.get('view-project-trading').hidden, true); assert.equal(ui.get('panel-trading').hidden, true); assert.ok(ui.current('view-experiments'));
  assert.equal(ui.get('view-trading').hidden, false, 'the server entry stays');
  assert.equal(ui.rows()[0].button.textContent, 'Add to project');
  ui.rows()[0].button.listeners.click(); await flush();
  assert.equal(ui.get('view-project-trading').hidden, false);
  assert.deepEqual(calls, [['remove', 'c1', 'p1', 'tessera.trading', 'key-1'], ['add', 'c1', 'p1', 'tessera.trading', null, 'key-2']]);
});

test('the shared market data tab belongs to the server and cannot be opened from a project', async () => {
  const ui = await open(); await ui.select('with');
  await ui.click('server-shared-data');
  assert.equal(ui.get('trading-tab-data').hidden, false); assert.equal(ui.get('trading-panel-data').hidden, false);
  await ui.click('view-project-trading');
  assert.equal(ui.get('trading-tab-data').hidden, true); assert.equal(ui.get('trading-panel-data').hidden, true, 'the open tab is not kept');
  await ui.click('trading-tab-data');
  assert.equal(ui.get('trading-panel-data').hidden, true); assert.equal(ui.get('trading-panel-overview').hidden, false);
  await ui.click('server-shared-data');
  assert.ok(ui.current('view-trading')); assert.equal(ui.get('trading-tab-data').hidden, false); assert.equal(ui.get('trading-panel-data').hidden, false);
  await ui.click('view-project-trading'); await ui.select('without');
  assert.equal(ui.get('trading-tab-data').hidden, false, 'another project starts outside the project view');
});

test('a failed or malformed module read keeps the project view and its entry until the server confirms a change', async () => {
  const answers = { good: async () => ({ modules: [trading] }), gone: async () => ({ modules: [] }), failed: async () => { throw new Error('Control request failed (503).'); },
    empty: async () => ({}), nothing: async () => null, text: async () => ({ modules: 'none' }), entry: async () => ({ modules: [null] }) };
  let answer = 'good'; const ui = await open({ listProjectModules: () => answers[answer]() });
  await ui.select('p1'); await ui.click('view-project-trading');
  const kept = async () => {
    assert.ok(ui.current('view-project-trading'), answer); assert.equal(ui.get('view-project-trading').hidden, false, answer);
    assert.equal(ui.get('panel-trading').hidden, false, answer); assert.equal(ui.get('trading-project-note').hidden, false, answer);
    assert.equal(ui.get('trading-tab-data').hidden, true, answer);
    await ui.click('trading-tab-data'); assert.equal(ui.get('trading-panel-data').hidden, true, answer);
  };
  for (answer of ['failed', 'empty', 'nothing', 'text', 'entry']) {
    await ui.select('p1'); await kept();
    await ui.click('project-domain-modules'); await kept();
    assert.match(ui.get('project-modules-status').textContent, /could not be read/, answer);
    ui.get('project-modules-dialog').close();
  }
  answer = 'gone'; await ui.select('p1');
  assert.equal(ui.get('view-project-trading').hidden, true); assert.ok(ui.current('view-experiments'));
  answer = 'good'; await ui.select('p1'); await ui.click('view-project-trading');
  answer = 'failed'; await ui.select('p2');
  assert.equal(ui.get('view-project-trading').hidden, true, 'the answer of one project is not kept for another');
  assert.equal(ui.get('trading-project-note').hidden, true); assert.equal(ui.get('trading-tab-data').hidden, false);
});

test('a confirmed change of Trading holds even when the module list cannot be read again', async () => {
  let used = [trading]; let readable = true; let refuse = false;
  const change = next => async () => { readable = false; if (refuse) throw new Error('Control request failed (503).'); used = next; return {}; };
  const ui = await open({ listProjectModules: async () => { if (!readable) throw new Error('Control request failed (503).'); return { modules: used }; },
    deactivateProjectModule: change([]), activateProjectModule: change([trading]) });
  const press = async () => {
    readable = true; await ui.click('project-domain-modules');
    ui.rows()[0].button.listeners.click(); await flush();
    assert.match(ui.get('project-modules-status').textContent, /could not be read/);
    ui.get('project-modules-dialog').close();
  };
  await ui.select('p1'); await ui.click('view-project-trading');
  refuse = true; await press();
  assert.equal(ui.get('view-project-trading').hidden, false, 'a failed removal changes nothing');
  assert.ok(ui.current('view-project-trading'));
  refuse = false; await press();
  assert.equal(ui.get('view-project-trading').hidden, true, 'the removal was confirmed');
  assert.ok(ui.current('view-experiments')); assert.equal(ui.get('panel-trading').hidden, true);
  assert.equal(ui.get('trading-project-note').hidden, true);
  await press();
  assert.equal(ui.get('view-project-trading').hidden, false, 'the addition was confirmed');
});

test('a change repeated after a lost answer is a new command, not a replay of the old one', async () => {
  let used = [trading]; let lose = true; const replies = new Map(); const keys = [];
  // Like the control plane, a known key replays its answer and changes nothing.
  const once = (key, change) => {
    keys.push(key);
    if (!replies.has(key)) { change(); replies.set(key, {}); }
    if (lose) { lose = false; throw new Error('Command outcome is unknown.'); }
    return replies.get(key);
  };
  const ui = await open({ listProjectModules: async () => ({ modules: used }),
    deactivateProjectModule: async (_id, _project, _module, key) => once(key, () => { used = []; }),
    activateProjectModule: async (_id, _project, _module, _body, key) => once(key, () => { used = [trading]; }) });
  const press = async () => { ui.rows()[0].button.listeners.click(); await flush(); };
  await ui.select('p1'); await ui.click('project-domain-modules');
  await press(); assert.equal(ui.rows()[0].button.textContent, 'Add to project', 'the removal arrived although its answer was lost');
  await press(); assert.equal(ui.rows()[0].button.textContent, 'Remove from project');
  await press(); assert.equal(ui.rows()[0].button.textContent, 'Add to project', 'the second removal at the same revision takes effect');
  assert.equal(new Set(keys).size, 3);
});

test('a conflict other than unfinished campaigns shows its own error', async () => {
  const ui = await open({ deactivateProjectModule: async () => { throw new Error('Control request failed (409). Refresh.'); } });
  await ui.select('with'); await ui.click('project-domain-modules');
  ui.rows()[0].button.listeners.click(); await flush();
  assert.equal(ui.get('project-modules-dialog').children.find(node => node.className === 'dialog-notice').textContent, 'Control request failed (409). Refresh.');
});

test('a refused removal is explained in the dialog and changes nothing', async () => {
  const connection = new ControlConnection(async url => url.endsWith('/me') ? Response.json({ principal_id: 'human', org_id: 'org', role: 'human' })
    : Response.json({ code: 'module_in_use_by_active_campaigns' }, { status: 409 }));
  await connection.connect({ id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', token: 'x'.repeat(43) });
  const ui = await open({ deactivateProjectModule: (_id, ...args) => connection.deactivateProjectModule(...args) });
  await ui.select('with'); await ui.click('project-domain-modules');
  ui.rows()[0].button.listeners.click(); await flush();
  const region = ui.get('project-modules-dialog').children.find(node => node.className === 'dialog-notice');
  assert.equal(region.textContent, 'Unfinished campaigns in this project still use this module. Finish or cancel them first.');
  assert.equal(region.hidden, false); assert.equal(ui.get('view-project-trading').hidden, false);
  assert.equal(ui.rows()[0].button.textContent, 'Remove from project');
});

test('a module not enabled on the server cannot be added, and others than people only read', async () => {
  const listModules = async () => ({ modules: [module('tessera.robotics', { enabled: false }), trading] });
  const person = await open({ listModules }); await person.select('with'); await person.click('project-domain-modules');
  assert.match(person.rows()[0].text.join(' '), new RegExp(NOT_ENABLED)); assert.equal(person.rows()[0].button, undefined); assert.ok(person.rows()[1].button);
  const agent = await open({ listModules }, { role: 'agent' }); await agent.select('with'); await agent.click('project-domain-modules');
  assert.equal(agent.rows().length, 2); assert.ok(agent.rows().every(row => !row.button));
  assert.match(agent.get('project-modules-status').textContent, /not change them/);
});

test('each state of a module says what it means and what to do next', () => {
  const guide = state => rules.moduleGuidance({ id: 'tessera.robotics', active: true, available: true, note: '', ...state });
  const { GUIDANCE } = rules;
  assert.equal(guide({ available: false, note: NOT_INSTALLED }), GUIDANCE.notInstalled);
  assert.equal(guide({ available: false, note: NOT_ENABLED }), GUIDANCE.notEnabled);
  assert.equal(guide({ active: false, available: false, note: NOT_ENABLED }), GUIDANCE.addLater);
  assert.equal(guide({ active: false }), GUIDANCE.inactive);
  for (const id of ['tessera.materials', 'tessera.robotics', 'tessera.worldsim', 'demo.other']) assert.equal(guide({ id }), GUIDANCE.campaigns);
  assert.equal(guide({ id: 'tessera.trading' }), GUIDANCE.trading);
});

const robotics = module('tessera.robotics');
const status = ui => ui.get('project-modules-status').textContent;
const labels = ui => ui.rows().map(row => row.text[0]);
test('a lost connection keeps the module cards, marks them and offers another try', async () => {
  let used = [robotics]; let down = false; const outage = () => { if (down) throw new Error('Control plane unavailable.'); };
  const ui = await open({ listModules: async () => { outage(); return { modules: [trading, robotics] }; },
    listProjectModules: async () => { outage(); return { modules: used }; },
    activateProjectModule: async () => { used = [robotics, trading]; down = true; return {}; } });
  await ui.select('p1'); await ui.click('project-domain-modules');
  assert.equal(ui.get('project-modules-retry').hidden, true); assert.equal(status(ui), '');
  assert.ok(ui.rows()[1].text.includes(rules.GUIDANCE.campaigns));
  ui.rows()[0].button.listeners.click(); await flush();
  assert.deepEqual(labels(ui), ['Trading', 'Robotics']); assert.match(status(ui), /may be out of date/);
  assert.ok(ui.rows()[0].text.includes('Active on this project'), 'the confirmed change is shown');
  assert.ok(ui.rows().every(row => !row.button), 'nothing is changed from an old list');
  assert.equal(ui.get('project-modules-retry').hidden, false);
  await ui.click('project-modules-retry'); assert.deepEqual(labels(ui), ['Trading', 'Robotics']);
  down = false; await ui.click('project-modules-retry');
  assert.equal(status(ui), ''); assert.equal(ui.get('project-modules-retry').hidden, true); assert.ok(ui.rows()[0].button);
});

test('a failed read of the server list alone keeps the cards of the modules not in use', async () => {
  let down = false; const ui = await open({ listModules: async () => { if (down) throw new Error('Control request failed (503).'); return { modules: [trading, robotics] }; } });
  await ui.select('with'); await ui.click('project-domain-modules');
  down = true; await ui.click('project-domain-modules'); assert.equal(labels(ui).length, 2, 'an open dialog is not read again');
  ui.get('project-modules-dialog').close(); await ui.click('project-domain-modules');
  assert.deepEqual(labels(ui), ['Trading', 'Robotics']); assert.match(status(ui), /server could not be read again/);
});

test('the cards of one project are never kept for another', async () => {
  const ui = await open({ listProjectModules: async (_id, project) => { if (project === 'p2') throw new Error('Control plane unavailable.'); return { modules: [robotics] }; } });
  await ui.select('p1'); await ui.click('project-domain-modules'); assert.ok(labels(ui).includes('Robotics'));
  ui.get('project-modules-dialog').close(); await ui.select('p2'); await ui.click('project-domain-modules');
  assert.deepEqual(labels(ui), []); assert.equal(status(ui), 'The modules of this project could not be read.');
});

test('a refused read removes the cards, and a 401 or 403 also ends the session', async () => {
  for (const refusal of Object.values(refusals)) for (const code of [401, 403, 404]) {
    let refuse = false; let ended = false; const connection = { id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role: 'human', kind: 'human_session' };
    const ui = await open({ status: async () => (ended ? null : connection), listProjectModules: async () => {
      if (!refuse) return { modules: [robotics] };
      ended = code !== 404; return refusal(code);
    } });
    await ui.select('p1'); await ui.click('project-domain-modules'); assert.ok(labels(ui).includes('Robotics'));
    ui.get('project-modules-dialog').close(); refuse = true; await ui.click('project-domain-modules');
    assert.deepEqual(labels(ui), [], String(code)); assert.ok(ui.get('notice').textContent.includes(REFUSAL));
    assert.equal(ui.get('project-modules-dialog').open, code === 404); assert.equal(ui.get('project-domain-modules').hidden, ended);
  }
});

test('a server list refused with the session ends it, also when the project list was read', async () => {
  for (const refusal of Object.values(refusals)) for (const ends of [true, false]) {
    let ended = false; let refuse = false; const connection = { id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role: 'human', kind: 'human_session' };
    const ui = await open({ status: async () => (ended ? null : connection), listModules: async () => {
      if (!refuse) return { modules: [trading] };
      ended = ends; return refusal(ends ? 401 : 403);
    } });
    await ui.select('with'); refuse = true; await ui.click('project-domain-modules'); // Trading has no readiness card, which would notice too.
    assert.equal(ui.get('project-domain-modules').hidden, ends); assert.equal(ui.get('project-modules-dialog').open, !ends);
    if (ends) assert.match(ui.get('notice').textContent, /The connection ended/); else assert.deepEqual(labels(ui), ['Trading']);
  }
});

test('only the HTTP status makes a failed read a refusal, for the server list too', async () => {
  // A failure whose words happen to name a refusal keeps the list, marked as old.
  let fail = null; const ui = await open({ listModules: async () => fail?.() ?? { modules: [trading, robotics] } });
  await ui.select('p1'); await ui.click('project-domain-modules'); assert.deepEqual(labels(ui), ['Trading', 'Robotics']);
  fail = () => { throw Object.assign(new Error('Upstream said (403).'), { httpStatus: 500 }); };
  ui.get('project-modules-dialog').close(); await ui.click('project-domain-modules'); assert.deepEqual(labels(ui), ['Trading', 'Robotics']);
  for (const refusal of Object.values(refusals)) for (const code of [401, 403, 404]) {
    fail = null; await ui.click('project-modules-retry'); assert.deepEqual(labels(ui), ['Trading', 'Robotics']);
    fail = () => refusal(code); ui.get('project-modules-dialog').close(); await ui.click('project-domain-modules');
    assert.deepEqual(labels(ui), [], String(code));
  }
});

test('a person who is offline is told that, not that they lack permission', async () => {
  const connection = { id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role: 'human', kind: 'human_session' };
  let health = 'online'; const ui = await open({ status: async () => ({ ...connection, health }) });
  await ui.select('with'); await ui.click('project-domain-modules'); assert.ok(ui.rows()[0].button);
  ui.get('project-modules-dialog').close(); health = 'offline'; await ui.click('project-domain-modules');
  assert.match(status(ui), /Changes are unavailable/); assert.equal(ui.rows()[0].button, undefined);
});

test('the newer of the two lists says whether a module in use can be used', async () => {
  const down = () => { throw new Error('Control request failed (500).'); };
  const list = (...modules) => () => ({ modules }); let server = list(trading, robotics); let used = list(robotics);
  const ui = await open({ listModules: async () => server(), listProjectModules: async () => used() });
  const card = () => ui.rows().find(row => row.text[0] === 'Robotics').text.join(' ');
  await ui.select('p1'); await ui.click('project-domain-modules'); assert.ok(card().includes(rules.GUIDANCE.campaigns));
  server = down; used = list(module('tessera.robotics', { enabled: false }));
  ui.get('project-modules-dialog').close(); await ui.click('project-domain-modules');
  assert.ok(card().includes(rules.GUIDANCE.notEnabled)); assert.deepEqual(labels(ui), ['Trading', 'Robotics']);
  assert.equal(ui.rows()[0].button, undefined, 'nothing is added from an old server list');
  assert.equal(ui.rows()[1].button.textContent, 'Remove from project');
  used = down; await ui.click('project-modules-retry');
  assert.ok(card().includes(rules.GUIDANCE.notEnabled), 'an outage does not bring the older answer back');
  used = list(module('tessera.robotics', { installed: false, enabled: false })); await ui.click('project-modules-retry');
  assert.ok(card().includes(rules.GUIDANCE.notInstalled));
  server = list(trading, robotics); used = down; await ui.click('project-modules-retry');
  assert.ok(card().includes(rules.GUIDANCE.campaigns), 'the server list is the newer one');
  server = list(trading); await ui.click('project-modules-retry'); assert.ok(card().includes(rules.GUIDANCE.notInstalled));
  server = down; await ui.click('project-modules-retry'); assert.ok(card().includes(rules.GUIDANCE.notInstalled));
});

test('a refused read after a failed change keeps the error of the change and the keyboard focus', async () => {
  for (const refusal of Object.values(refusals)) for (const code of [401, 403, 404]) {
    let refuse = false; let ended = false; let focused = 0;
    const connection = { id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role: 'human', kind: 'human_session' };
    const ui = await open({ status: async () => (ended ? null : connection), listProjectModules: async () => {
      if (!refuse) return { modules: [robotics] };
      ended = code !== 404; return refusal(code);
    }, deactivateProjectModule: async () => { refuse = true; throw new Error('Command outcome is unknown.'); } });
    ui.get('project-modules-heading').focus = () => { focused++; };
    await ui.select('p1'); await ui.click('project-domain-modules');
    ui.rows().find(row => row.text[0] === 'Robotics').button.listeners.click(); await flush();
    const shown = [ui.get('notice'), ...ui.get('project-modules-dialog').children].map(node => node.textContent).join(' ');
    assert.match(shown, /Command outcome is unknown\./); assert.ok(shown.includes(REFUSAL));
    assert.deepEqual(labels(ui), []); assert.equal(focused, 1);
    assert.equal(ui.get('project-modules-dialog').open, code === 404); assert.equal(ui.get('project-domain-modules').hidden, ended);
  }
});

test('a reopened dialog shows no old cards while it is being read', async () => {
  let waiting = null; const ui = await open({ listProjectModules: async () => { await waiting; return { modules: [robotics] }; } });
  await ui.select('p1'); await ui.click('project-domain-modules'); assert.ok(labels(ui).includes('Robotics'));
  ui.get('project-modules-dialog').close();
  let answer; waiting = new Promise(resolve => { answer = resolve; }); await ui.click('project-domain-modules');
  ui.health('offline'); assert.deepEqual(labels(ui), []); assert.match(status(ui), /^Reading/);
  answer(); await flush(); assert.ok(labels(ui).includes('Robotics'));
  ui.health('offline'); assert.ok(ui.rows().every(row => !row.button), 'cards that were read still follow the connection');
});
