import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import { AUTONOMY_TEXT } from '../agent-autonomy-overview.mjs';
import { createAgentsView } from '../agents.mjs';
import { createCampaignsView } from '../campaigns.mjs';
import { createHealthView } from '../health.mjs';
import { createInboxPanel } from '../inbox.mjs';
import { createProjectGlance } from '../project-glance.mjs';
import * as mcpConnectors from '../mcp-connectors.mjs';
import { PHYSICAL_AI_TEXT as TEXT, activityLines, physicalAiAttributed, physicalAiCampaignModule, physicalAiFinish, physicalAiModules, physicalAiRows, physicalAiServer, physicalAiStart, physicalAiUnattributed, physicalAiView, summarizeCampaigns } from '../physical-ai-overview.mjs';
import * as planTerms from '../plan-terms.mjs';
import * as rules from '../project-create.mjs';
import { createTradingView } from '../trading.mjs';

const read = name => readFileSync(new URL(`../${name}`, import.meta.url), 'utf8');
const html = read('index.html');
const AT = '2026-01-02T03:04:05Z';
const formatTime = value => `<${value}>`;
const module = (name, state = {}) => ({ module_id: `tessera.${name}`, installed: true, enabled: true, revision: 1, activated_at: AT, ...state });
const listed = (name, state = {}) => ({ module_id: `tessera.${name}`, installed: true, enabled: true, active: true, activation_problem: null, ...state });
const campaign = (id, status, created_at = AT) => ({ id, status, created_at });
const error = httpStatus => Object.assign(new Error('Fixed words.'), { httpStatus });
const UNCONFIRMED = 'Enabled; activation not confirmed on this server';

test('only the three covered modules get a row, in a fixed order', () => {
  const reply = { modules: [module('worldsim'), module('trading'), module('materials'), module('robotics'), null, {}] };
  assert.deepEqual(physicalAiRows(reply, null).map(row => row.name), ['Materials science', 'Robotics', 'World simulation']);
  for (const other of [{ modules: [module('trading')] }, { modules: [] }, { modules: 'none' }, {}, null]) assert.deepEqual(physicalAiModules(other), []);
});

test('readiness comes from the reported booleans and claims nothing without them', () => {
  const state = (item, server) => physicalAiRows({ modules: [item] }, server && { modules: [server] })[0];
  assert.equal(state(module('robotics'), listed('robotics')).readiness, 'Ready');
  // Without the server's word that the module is active, it is never called ready.
  for (const server of [undefined, listed('materials'), listed('robotics', { active: undefined }), listed('robotics', { active: 'yes' }), listed('robotics', { active: null })]) {
    const row = state(module('robotics'), server); assert.deepEqual([row.state, row.readiness, row.tone], ['unconfirmed', UNCONFIRMED, 'neutral']);
  }
  assert.equal(state(module('robotics', { enabled: false })).readiness, 'Not enabled on this server');
  assert.equal(state(module('robotics', { installed: false })).readiness, 'Not installed on this server');
  assert.equal(state(module('robotics', { installed: false, enabled: false })).state, 'notInstalled');
  for (const odd of [{ enabled: undefined }, { installed: 'yes' }, { enabled: 1 }]) assert.equal(state(module('robotics', odd)).state, 'unknown');
  assert.equal(state(module('robotics'), listed('robotics', { active: false })).readiness, 'Enabled but not active on this server');
});

test('a row shows the activation date, the reported problem and the required checks as plain text', () => {
  const details = (item, server) => physicalAiRows({ modules: [item] }, { modules: [server] }, { formatTime })[0].details;
  assert.deepEqual(details(module('materials'), listed('materials', { required_checks: ['units', 'lookahead'], required_check_status: { units: 'verifiable', lookahead: 'unverifiable' } })),
    [`Active on this project since: <${AT}>`, 'Required checks: units, lookahead (this server cannot verify it).']);
  assert.deepEqual(details(module('materials', { activated_at: 'soon' }), listed('materials', { active: false, activation_problem: 'digest_mismatch' })),
    ['Active on this project since: not recorded', 'Problem: the installed version differs from the approved one.']);
  assert.equal(details(module('materials'), listed('materials', { active: false, activation_problem: 'config_refused:\u202ex' }))[1], 'Problem: config_refused:\\u202Ex.');
  assert.equal(details(module('materials'), listed('materials', { active: false, activation_problem: 7 }))[1], 'The server did not report why.');
  assert.equal(details(module('materials'), listed('materials', { required_checks: 'all' })).length, 1);
});

test('campaigns are counted by status, with the newest first and a full page called at least', () => {
  const found = summarizeCampaigns({ campaigns: [campaign('c4', 'failed'), campaign('c3', 'succeeded'), campaign('c2', 'running'), campaign('c1', 'succeeded')] });
  assert.deepEqual(found.statuses, [['running', 1], ['succeeded', 2], ['failed', 1]]);
  assert.deepEqual(activityLines(found, { formatTime }), ['Campaigns in this project: 4', 'Overview: 1 active · 2 completed · 1 failed or blocked', 'By status: 1 running · 2 succeeded · 1 failed', `Latest activity: <${AT}> (failed)`, `Newest campaign: failed, submitted <${AT}>`, TEXT.scope]);
  const page = count => activityLines(summarizeCampaigns({ campaigns: Array.from({ length: count }, (_, index) => campaign(`c${index}`, 'running')) }))[0];
  assert.equal(page(49), 'Campaigns in this project: 49');
  assert.equal(page(50), 'Campaigns in this project: at least 50 (only the newest 50 were read)');
});

test('an empty project gets guidance; malformed replies are not taken for one', () => {
  assert.deepEqual(activityLines(summarizeCampaigns({ campaigns: [] })), [TEXT.empty, TEXT.guidance]);
  for (const reply of [null, undefined, {}, { campaigns: {} }, []]) assert.equal(summarizeCampaigns(reply), null);
  assert.deepEqual(activityLines(null), [TEXT.activityMissing]);
  const found = summarizeCampaigns({ campaigns: [null, {}, { id: 'x', status: '' }, campaign('c1', 'constructor', 5)] });
  assert.deepEqual([found.total, found.malformed, found.statuses], [1, 3, [['constructor', 1]]]);
  const lines = activityLines(found); assert.ok(lines.includes('Newest campaign: constructor, submitted not recorded')); assert.ok(lines.some(line => line.startsWith('3 campaign record(s)')));
  assert.ok(!activityLines(summarizeCampaigns({ campaigns: [null] })).includes(TEXT.empty));
});

test('a failed read keeps the earlier answer and a refused one removes it', () => {
  const used = { modules: [module('robotics')] }; const modules = { value: { modules: [listed('robotics')] } }; const campaigns = { value: { campaigns: [campaign('c1', 'running')] } };
  const good = physicalAiFinish(physicalAiStart(null, used), modules, campaigns, AT);
  assert.equal(physicalAiView(good, { formatTime }).status, `Last complete read: <${AT}>.`);
  assert.equal(physicalAiStart(null, null, error(500)), null);
  assert.equal(physicalAiStart(good, { modules: [] }), null);
  for (const status of [401, 403, 404]) assert.equal(physicalAiStart(good, null, error(status)), null);
  const old = physicalAiView(physicalAiStart(good, null, new Error('Control request failed (403).')), { formatTime });
  assert.equal(old.status, `${TEXT.modulesOld} Last complete read: <${AT}>.`, 'the words of an error decide nothing'); assert.deepEqual(old.rows.map(row => row.readiness), [UNCONFIRMED]);

  const again = physicalAiStart(good, used); const later = '2026-02-02T00:00:00Z';
  const failed = physicalAiFinish(again, modules, { error: error(503) }, later); const view = physicalAiView(failed, { formatTime });
  assert.equal(view.status, `${TEXT.activityOld} Last complete read: <${AT}>.`); assert.equal(view.activity[0], 'Campaigns in this project: 1');
  assert.equal(physicalAiFinish(again, modules, { error: error(403) }, later).activity, null);
  assert.ok(physicalAiView(physicalAiFinish(again, { error: error(503) }, campaigns, later)).status.startsWith(TEXT.serverOld));
  assert.ok(physicalAiView(physicalAiFinish(again, { error: error(403) }, campaigns, later)).status.startsWith(TEXT.serverMissing));
});

test('ready needs a server list that confirms it: not a loading, failed or refused one', () => {
  const used = { modules: [module('robotics')] }; const campaigns = { value: { campaigns: [] } };
  const label = state => physicalAiView(state).rows[0].readiness;
  const first = physicalAiStart(null, used); assert.equal(label(first), UNCONFIRMED, 'loading');
  for (const status of [401, 403, 404, 500, 503]) assert.equal(label(physicalAiFinish(first, { error: error(status) }, campaigns, AT)), UNCONFIRMED, String(status));
  assert.equal(label(physicalAiFinish(first, { value: { modules: [] } }, campaigns, AT)), UNCONFIRMED, 'not listed');
  const ready = physicalAiFinish(first, { value: { modules: [listed('robotics')] } }, campaigns, AT); assert.equal(label(ready), 'Ready');
  assert.equal(label(physicalAiStart(ready, used)), 'Ready', 'a confirmed answer stays while it is read again');
  const failed = physicalAiFinish(physicalAiStart(ready, used), { error: error(503) }, campaigns, AT); assert.equal(label(failed), UNCONFIRMED);
  assert.equal(label(physicalAiStart(failed, used)), UNCONFIRMED, 'reading again confirms nothing yet');
  const old = physicalAiStart(ready, null, error(503)); assert.equal(label(old), UNCONFIRMED, 'the project list could not be read again');
  assert.equal(label(physicalAiStart(old, used)), UNCONFIRMED, 'nor does reading again after that');
  assert.equal(label(physicalAiFinish(physicalAiStart(old, used), { value: { modules: [listed('robotics')] } }, campaigns, AT)), 'Ready');
  // A module that was reported inactive never turns ready because the next read gave no answer.
  const inactive = physicalAiFinish(first, { value: { modules: [listed('robotics', { active: false })] } }, campaigns, AT);
  assert.equal(label(physicalAiFinish(physicalAiStart(inactive, used), { error: error(403) }, campaigns, AT)), UNCONFIRMED);
  assert.equal(label(physicalAiFinish(physicalAiStart(inactive, used), { error: error(503) }, campaigns, AT)), 'Enabled but not active on this server');
});

test('a server list read after the project list decides whether a module is enabled', () => {
  const used = { modules: [module('robotics')] }; const campaigns = { value: { campaigns: [] } }; const list = state => ({ value: { modules: [listed('robotics', state)] } });
  const label = state => physicalAiView(state).rows[0].readiness;
  const ready = physicalAiFinish(physicalAiStart(null, used), list(), campaigns, AT); assert.equal(label(ready), 'Ready');
  const off = physicalAiServer(ready, list({ enabled: false, active: false })); assert.equal(label(off), 'Not enabled on this server');
  assert.equal(label(physicalAiServer(off, { error: error(503) })), 'Not enabled on this server', 'the last answer still says so');
  assert.equal(label(physicalAiServer(off, list())), 'Ready', 'enabled again');
  assert.equal(label(physicalAiStart(off, used)), UNCONFIRMED, 'the project list is newer now');
  const wasOff = physicalAiFinish(physicalAiStart(null, { modules: [module('robotics', { enabled: false })] }), list({ enabled: false, active: false }), campaigns, AT);
  assert.equal(label(physicalAiServer(wasOff, list())), 'Ready', 'enabled after the project list was read');
  assert.equal(label(physicalAiServer(physicalAiStart(ready, null, error(503)), list())), UNCONFIRMED, 'the project list is still old');
  assert.equal(label(physicalAiServer(ready, { value: {} })), UNCONFIRMED, 'an unusable reply confirms nothing');
  assert.equal(physicalAiServer(ready, { error: error(403) }).server, null);
});

test('the list read last also decides whether a module is installed', () => {
  const campaigns = { value: { campaigns: [] } }; const gone = { installed: false, enabled: false, active: false };
  const label = state => physicalAiView(state).rows[0].readiness; const list = state => ({ value: { modules: [listed('robotics', state)] } });
  const start = state => physicalAiFinish(physicalAiStart(null, { modules: [module('robotics', state)] }), list(state && { ...state, active: false }), campaigns, AT);
  const missing = start({ installed: false, enabled: false }); assert.equal(label(missing), 'Not installed on this server');
  assert.equal(label(physicalAiServer(missing, list())), 'Ready', 'installed and enabled since');
  assert.equal(label(physicalAiServer(missing, list({ enabled: false, active: false }))), 'Not enabled on this server', 'only installed since');
  const ready = start(); assert.equal(label(ready), 'Ready');
  assert.equal(label(physicalAiServer(ready, list(gone))), 'Not installed on this server', 'uninstalled since');
  assert.equal(label(physicalAiServer(ready, list({ ...gone, enabled: true }))), 'Not installed on this server', 'uninstalled while enabled');
  assert.equal(label(physicalAiServer(missing, list({ installed: 'yes' }))), 'Not installed on this server', 'only a boolean counts');
  // An earlier server list never overrules a newer project list.
  assert.equal(label(physicalAiStart(physicalAiServer(ready, list(gone)), { modules: [module('robotics')] })), UNCONFIRMED);
});

test('the card opens the default view, is hidden at first and only reads', () => {
  const view = html.indexOf('<div data-workspace-view="experiments">'); const start = html.indexOf('<section id="physical-ai"'); const card = html.slice(start, html.indexOf('</section>', start));
  // Only the project summary comes before it.
  assert.deepEqual([...html.slice(view, start).matchAll(/<section id="([^"]+)"/g)].map(match => match[1]), ['project-glance']);
  assert.match(card, /^<section id="physical-ai"[^>]*aria-labelledby="physical-ai-heading" hidden>/);
  assert.match(card, /<h2 id="physical-ai-heading">Module readiness &amp; recent activity<\/h2>/);
  assert.match(card, /<p id="physical-ai-status"[^>]*role="status">/); assert.doesNotMatch(card, /<button|<form|<input/);
});

test('project-create.mjs exports every name the renderer imports from it', () => {
  const names = /^import \{ ([^}]+) \} from '\.\/project-create\.mjs';$/m.exec(read('renderer.mjs'))[1].split(', ');
  for (const name of names) assert.ok(name in rules, name);
});

// Run the whole renderer against a small document.
class Element {
  constructor(tagName = '') { Object.assign(this, { tagName, children: [], listeners: {}, dataset: {}, attributes: {}, hidden: false, disabled: false, textContent: '', value: '', isConnected: true }); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  contains(node) { return this === node || this.children.some(child => child.contains?.(node)); }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  querySelector() { return this.submit ??= new Element(); }
  focus() {} reset() {} close() {} showModal() {}
}
const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve)); };
const deferred = () => { const made = {}; made.promise = new Promise((resolve, reject) => Object.assign(made, { resolve, reject })); return made; };
async function open(overrides) {
  const nodes = new Map(); const get = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const calls = [];
  const replies = { status: async () => ({ id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role: 'human' }), commandId: async () => 'key',
    listModules: async () => ({ modules: [listed('robotics')] }), listProjectModules: async () => ({ modules: [module('robotics')] }), recentCampaigns: async () => ({ campaigns: [campaign('c1', 'running')] }), ...overrides };
  // Unrelated panels get an empty reply and may report themselves unavailable.
  const api = new Proxy(replies, { get: (target, name) => (...args) => { calls.push([name, ...args]); return target[name] ? target[name](...args) : Promise.resolve({
    projects: [], tasks: [], workers: [], events: [], threads: [], messages: [], artifacts: [], decisions: [], experiments: [], remote_workflows: [], studies: [], turns: [], proposals: [], conversation: null }); } });
  const context = vm.createContext({ window: { tessera: api }, ...rules, ...planTerms, ...mcpConnectors, createAgentsView, createCampaignsView, createHealthView, createInboxPanel, createProjectGlance, createTradingView,
    createLastProject: () => ({ read: () => null, remember() {} }), TextDecoder, Uint8Array,
    document: { activeElement: null, getElementById: get, createElement: tag => new Element(tag), createComment: () => ({ remove() {} }), querySelector: get, querySelectorAll: () => [] } });
  vm.runInContext(`${read('renderer.mjs').replace(/^import .*;\n/gm, '')}\nglobalThis.hooks = { selectProject, clearContext, connect: id => { connectionId = id; } };`, context);
  await flush();
  const words = node => [node.textContent, ...node.children.map(words)].join(' ');
  return { calls, replies, words: id => words(get(id)), connect: () => context.hooks.connect('c1'), text: id => get(id).textContent, clear: () => context.hooks.clearContext(), hidden: () => get('physical-ai').hidden, status: () => get('physical-ai-status').textContent,
    buttons: () => get('physical-ai-cards').children.flatMap(card => card.children).flatMap(node => node.children).filter(node => node.tagName === 'button'), node: get, document: context.document,
    cards: () => get('physical-ai-cards').children.map(card => card.children.map(node => node.textContent)),
    click: async id => { void get(id).listeners.click(); await flush(); },
    refresh: async () => { void get('refresh').listeners.click(); await flush(); },
    select: async id => { void context.hooks.selectProject({ id, name: id }).catch(() => {}); await flush(); } };
}

test('the card shows with a covered module, reads one bounded page and goes with the project', async () => {
  const ui = await open({ listProjectModules: async (_id, project) => ({ modules: [module(project === 'p1' ? 'robotics' : 'trading')] }) });
  await ui.select('p2'); assert.equal(ui.hidden(), true); assert.ok(!ui.calls.some(([name]) => name === 'recentCampaigns'), 'no card, no read');
  await ui.select('p1'); assert.equal(ui.hidden(), false);
  assert.deepEqual(ui.cards().map(card => card.slice(0, 2)), [['Robotics', 'Ready'], ['Recent activity', 'Campaigns in this project: 1']]);
  assert.equal(JSON.stringify(ui.calls.filter(([name]) => name === 'recentCampaigns')), JSON.stringify([['recentCampaigns', undefined, 'p1', { offset: 0, limit: 50 }]]));
  await ui.select('p2'); assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []);
  await ui.select('p1'); ui.clear(); assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []);
});

test('an answer that arrives after the project or the connection changed is dropped', async () => {
  const modules = deferred(); const campaigns = deferred();
  const ui = await open({ listProjectModules: async (_id, project) => project === 'slow' ? modules.promise : { modules: project === 'p1' ? [module('robotics')] : [] }, recentCampaigns: () => campaigns.promise });
  await ui.select('slow'); await ui.select('none'); modules.resolve({ modules: [module('robotics')] }); await flush();
  assert.equal(ui.hidden(), true);
  await ui.select('p1'); assert.equal(ui.status(), TEXT.reading); assert.equal(ui.cards().length, 1);
  await ui.select('none'); campaigns.resolve({ campaigns: [campaign('c1', 'running')] }); await flush();
  assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []);
  ui.replies.recentCampaigns = () => new Promise(resolve => { ui.late = resolve; });
  await ui.select('p1'); ui.clear(); ui.late({ campaigns: [] }); await flush();
  assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []);
});

test('a partial failure shows what was read, and a failed refresh keeps the card of the same project only', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const ui = await open({ recentCampaigns: fail }); await ui.select('p1');
  assert.deepEqual(ui.cards().map(card => card.slice(0, 2)), [['Robotics', 'Ready'], ['Recent activity', TEXT.activityMissing]]);
  ui.replies.recentCampaigns = async () => ({ campaigns: [] }); await ui.select('p1');
  assert.deepEqual(ui.cards()[1], ['Recent activity', TEXT.empty, TEXT.guidance]);
  ui.replies.listProjectModules = fail; await ui.select('p1');
  assert.equal(ui.hidden(), false); assert.ok(ui.status().startsWith(TEXT.modulesOld)); assert.equal(ui.cards().length, 2);
  assert.equal(ui.cards()[0][1], UNCONFIRMED, 'an old module list calls nothing ready');
  await ui.select('p2'); assert.equal(ui.hidden(), true);
});

test('Refresh that fails before the project is read again marks the card as old', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const ui = await open({}); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready');
  const working = { ...ui.replies }; const reads = () => ui.calls.filter(([name]) => name === 'listProjectModules').length; const before = reads();
  Object.assign(ui.replies, { projects: fail, listModules: fail, listProjectModules: fail, recentCampaigns: fail }); await ui.refresh();
  assert.equal(reads(), before, 'the project was not read again');
  assert.equal(ui.hidden(), false); assert.ok(ui.status().startsWith(TEXT.modulesOld)); assert.match(ui.status(), /Last complete read/);
  assert.deepEqual(ui.cards().map(card => card.slice(0, 2)), [['Robotics', UNCONFIRMED], ['Recent activity', 'Campaigns in this project: 1']]);
  Object.assign(ui.replies, working, { projects: async () => ({ projects: [] }) }); await ui.refresh();
  assert.equal(ui.cards()[0][1], 'Ready'); assert.ok(ui.status().startsWith('Last complete read'));
});

test('Refresh that fails while the campaigns are still being read waits for them and claims no complete read', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const answers = [['answered', campaigns => campaigns.resolve({ campaigns: [campaign('c1', 'running'), campaign('c2', 'failed')] }), 'Campaigns in this project: 2'],
    ['refused', campaigns => campaigns.reject(error(403)), TEXT.activityMissing], ['failed', campaigns => campaigns.reject(new Error('Control request failed (503).')), null]];
  for (const earlier of [false, true]) for (const [kind, settle, line] of answers) {
    const name = `${earlier ? 'read before' : 'first read'}, ${kind}`;
    const ui = await open({}); ui.connect(); if (earlier) await ui.select('p1');
    const complete = earlier ? ` ${ui.status()}` : ''; const counts = earlier ? ['Campaigns in this project: 1'] : [];
    const campaigns = deferred(); const working = { ...ui.replies }; ui.replies.recentCampaigns = () => campaigns.promise; await ui.select('p1');
    assert.equal(ui.cards()[0][1], 'Ready', name); assert.equal(ui.status(), TEXT.reading, name);
    const reads = () => ui.calls.filter(([call]) => call === 'recentCampaigns').length; const before = reads();
    ui.replies.projects = fail; await ui.refresh();
    assert.equal(ui.status(), `${TEXT.modulesOld} ${TEXT.reading}${complete}`, name);
    assert.equal(ui.cards()[0][1], UNCONFIRMED, name); assert.deepEqual(ui.cards().slice(1).map(card => card[1]), counts, name);
    settle(campaigns); await flush();
    assert.equal(ui.status(), `${TEXT.modulesOld}${complete}`, name); assert.equal(ui.cards()[0][1], UNCONFIRMED, name);
    assert.equal(ui.cards()[1][1], line ?? counts[0] ?? TEXT.activityMissing, name); assert.equal(reads(), before, 'nothing is read twice');
    Object.assign(ui.replies, working, { projects: async () => ({ projects: [] }) }); await ui.refresh();
    assert.equal(ui.cards()[0][1], 'Ready', name); assert.match(ui.status(), /^Last complete read/, name);
  }
});

test('a complete read is dated only when the project list was not marked old meanwhile', () => {
  const used = { modules: [module('robotics')] }; const modules = { value: { modules: [listed('robotics')] } }; const campaigns = { value: { campaigns: [] } }; const later = '2026-02-02T00:00:00Z';
  const again = physicalAiStart(physicalAiFinish(physicalAiStart(null, used), modules, campaigns, AT), used);
  const waiting = physicalAiStart(again, null, null, { pending: true }); assert.equal(waiting.reading, true);
  assert.equal(physicalAiView(physicalAiFinish(waiting, modules, campaigns, later), { formatTime }).status, `${TEXT.modulesOld} Last complete read: <${AT}>.`);
  assert.equal(physicalAiView(physicalAiFinish(again, modules, campaigns, later), { formatTime }).status, `Last complete read: <${later}>.`);
  // A failure that replaced the open reads, or came when none was open, waits for nothing.
  assert.equal(physicalAiStart(again, null, error(503)).reading, false);
  assert.equal(physicalAiStart({ ...again, reading: false }, null, null, { pending: true }).reading, false);
  assert.equal(physicalAiStart(again, null, error(403), { pending: true }), null, 'a refusal still removes the card');
});

test('a failed Refresh leaves the card alone when the project was read again or changed', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const ui = await open({}); await ui.select('p1');
  ui.replies.tasks = fail; await ui.refresh();
  assert.equal(ui.cards()[0][1], 'Ready', 'an unrelated read failed'); assert.ok(ui.status().startsWith('Last complete read'));
  for (const project of ['p1', 'p2']) {
    const projects = deferred(); ui.replies.projects = () => projects.promise;
    await ui.refresh(); await ui.select(project); projects.reject(new Error('Control request failed (503).')); await flush();
    assert.equal(ui.cards()[0][1], 'Ready', project); assert.ok(ui.status().startsWith('Last complete read'));
  }
  ui.replies.projects = fail; ui.clear(); await ui.refresh(); assert.equal(ui.hidden(), true, 'no card, nothing to mark');
});

test('Refresh that fails before the project is read again marks the overview cards of the agents view as old, and only for a person', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const autonomy = { hostedAgents: async () => ({ agents: [] }), agentQuestions: async () => ({ questions: [] }),
    involvement: async () => ({ ok: true, value: { project_id: 'p1', configured_level: 'escalation', effective_level: 'escalation', downgrades: [], scopes: [] } }),
    ownerInbox: async () => ({ ok: true, value: { items: [], next_cursor: null, sources_unavailable: [] } }), listProjectMcpGrants: async () => ({ grants: [], next_offset: null }),
    agentMemoryCounts: async () => ({ ok: true, value: { total: 0, active: 0, by_kind: {} } }), agentContextFacts: async () => ({ ok: true, value: { contexts: [] } }) };
  const start = async overrides => {
    const ui = await open({ ...autonomy, ...overrides }); await ui.select('p1');
    await ui.click('view-agents'); await ui.click('view-agents'); // The first answer tells the shell who is connected.
    return ui;
  };
  const ui = await start({}); const status = () => ui.text('autonomy-status'); assert.equal(status(), AUTONOMY_TEXT.empty);
  const reads = () => ui.calls.filter(([name]) => Object.hasOwn(autonomy, name)).length; let before = reads();
  ui.replies.projects = fail; await ui.refresh();
  assert.equal(reads(), before, 'nothing of the card is read'); assert.match(status(), /^Could not be read again: Involvement level, .*may be out of date\.$/);
  assert.equal(ui.words('autonomy-rows').split(AUTONOMY_TEXT.old).length - 1, 4);
  assert.match(ui.text('agent-memory-status'), /^Could not be read again: Durable memory records, Shared context stores\./);
  ui.replies.projects = async () => ({ projects: [] }); await ui.refresh(); assert.equal(status(), AUTONOMY_TEXT.empty);
  const projects = deferred(); ui.replies.projects = () => projects.promise; await ui.refresh(); await ui.select('p1');
  projects.reject(new Error('Control request failed (503).')); await flush(); assert.equal(status(), AUTONOMY_TEXT.empty, 'read again meanwhile');
  const other = await start({ status: async () => ({ id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', role: 'agent' }) });
  other.replies.projects = fail; await other.refresh(); assert.equal(other.text('autonomy-status'), ''); assert.ok(!other.calls.some(([name]) => name === 'hostedAgents'));
});

test('a refused project list removes the card, whether the bridge returns or throws the refusal', async () => {
  for (const refuse of [async () => ({ ok: false, status: 403, message: 'Refused.' }), async () => { throw error(403); }]) {
    const ui = await open({}); await ui.select('p1'); assert.equal(ui.hidden(), false);
    ui.replies.listProjectModules = refuse; await ui.select('p1');
    assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []);
  }
});

// Desktop returns a refusal as a value, because Electron drops the status of an error. Remote Web throws it.
const refusals = { desktop: async status => ({ ok: false, status, message: 'Refused.' }), web: async status => { throw error(status); } };

test('a refused campaign read removes the earlier counts on Desktop and Remote Web', async () => {
  for (const [client, refuse] of Object.entries(refusals)) for (const status of [401, 403, 404]) {
    const ui = await open({}); await ui.select('p1'); assert.equal(ui.cards()[1][1], 'Campaigns in this project: 1');
    ui.replies.recentCampaigns = () => refuse(status); await ui.select('p1');
    assert.deepEqual(ui.cards().map(card => card.slice(0, 2)), [['Robotics', 'Ready'], ['Recent activity', TEXT.activityMissing]], `${client} ${status}`);
  }
  // An error that lost its status, as Electron passes it on, is no refusal, whatever it says.
  const ui = await open({}); await ui.select('p1');
  ui.replies.recentCampaigns = async () => { throw new Error('Control request failed (403).'); }; await ui.select('p1');
  assert.equal(ui.cards()[1][1], 'Campaigns in this project: 1'); assert.ok(ui.status().startsWith(TEXT.activityOld));
});

test('a refused server list never turns an inactive module ready', async () => {
  for (const refuse of Object.values(refusals)) {
    const ui = await open({ listModules: async () => ({ modules: [listed('robotics', { active: false })] }) }); await ui.select('p1');
    assert.equal(ui.cards()[0][1], 'Enabled but not active on this server');
    ui.replies.listModules = () => refuse(403); await ui.select('p1');
    assert.equal(ui.cards()[0][1], UNCONFIRMED); assert.ok(ui.status().startsWith(TEXT.serverMissing));
  }
});

test('a server answer shows at once, while the campaigns are still being read', async () => {
  const cases = [
    ['inactive', async () => ({ modules: [listed('robotics', { active: false })] }), 'Enabled but not active on this server', 'Last complete read'],
    ['failed', async () => { throw new Error('Control request failed (503).'); }, UNCONFIRMED, TEXT.serverOld],
    ...Object.entries(refusals).map(([client, refuse]) => [`${client} refused`, () => refuse(403), UNCONFIRMED, TEXT.serverMissing]),
  ];
  for (const [name, answer, label, status] of cases) {
    const ui = await open({}); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready');
    const campaigns = deferred(); Object.assign(ui.replies, { listModules: answer, recentCampaigns: () => campaigns.promise }); await ui.select('p1');
    assert.ok(!ui.cards().flat().includes('Ready'), name); assert.equal(ui.cards()[0][1], label, name);
    assert.equal(ui.status(), TEXT.reading); assert.equal(ui.cards()[1][1], 'Campaigns in this project: 1', 'the earlier counts stay for now');
    campaigns.resolve({ campaigns: [] }); await flush();
    assert.equal(ui.cards()[0][1], label, name); assert.ok(ui.status().startsWith(status), name); assert.equal(ui.cards()[1][1], TEXT.empty);
  }
});

test('refused campaigns lose their counts at once, while the server list is still being read', async () => {
  const ui = await open({}); await ui.select('p1');
  const server = deferred(); Object.assign(ui.replies, { listModules: () => server.promise, recentCampaigns: () => refusals.web(403) }); await ui.select('p1');
  assert.equal(ui.cards().length, 1); assert.equal(ui.status(), TEXT.reading);
  server.resolve({ modules: [listed('robotics')] }); await flush();
  assert.deepEqual(ui.cards().map(card => card[1]), ['Ready', TEXT.activityMissing]); assert.match(ui.status(), /^Last complete read/);
});

test('an early server answer from another project, or older than the Modules page, is dropped', async () => {
  const off = { modules: [listed('robotics', { active: false })] };
  const ui = await open({}); ui.connect(); await ui.select('p1'); const working = ui.replies.listModules;
  const old = deferred(); const campaigns = deferred();
  Object.assign(ui.replies, { listModules: () => old.promise, recentCampaigns: () => campaigns.promise }); await ui.select('p1');
  ui.replies.listModules = working; await ui.click('server-modules'); old.resolve(off); await flush();
  assert.equal(ui.cards()[0][1], 'Ready', 'the Modules page asked later'); assert.equal(ui.status(), TEXT.reading);
  const other = deferred(); ui.replies.listModules = () => other.promise; await ui.select('p1');
  ui.replies.listModules = working; await ui.select('p2'); other.resolve(off); await flush();
  assert.equal(ui.cards()[0][1], 'Ready', 'the answer was for p1');
});

test('a server list refused with the session clears the card before the campaigns answer', async () => {
  for (const refuse of Object.values(refusals)) {
    const ui = await open({}); await ui.select('p1');
    ui.replies.listModules = () => { ui.replies.status = async () => null; return refuse(401); }; ui.replies.recentCampaigns = () => new Promise(() => {});
    await ui.select('p1');
    assert.equal(ui.hidden(), true); assert.equal(ui.text('connection-status'), 'Not connected'); assert.match(ui.text('notice'), /The connection ended/);
  }
});

test('a card read that ends the session clears the card and the project', async () => {
  for (const refuse of Object.values(refusals)) for (const [name, status] of [['recentCampaigns', 401], ['recentCampaigns', 403], ['listModules', 401]]) {
    const ui = await open({}); await ui.select('p1'); assert.equal(ui.hidden(), false);
    // The connection aborts the other read, which then fails without a status.
    const other = name === 'listModules' ? 'recentCampaigns' : 'listModules';
    ui.replies[name] = () => { ui.replies.status = async () => null; return refuse(status); };
    ui.replies[other] = async () => { throw new Error('Connection changed.'); };
    await ui.select('p1');
    assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []); assert.equal(ui.status(), '');
    assert.equal(ui.text('connection-status'), 'Not connected'); assert.equal(ui.text('project-title'), 'Start with a question.');
    assert.match(ui.text('notice'), /The connection ended/);
  }
});

test('what the Modules page reads reaches the card, so nothing stays Ready after it', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const cases = [
    ['disabled', async () => ({ modules: [listed('robotics', { enabled: false, active: false })] }), 'Not enabled on this server', 'Last complete read'],
    ['failed', fail, UNCONFIRMED, TEXT.serverOld], ['unusable', async () => ({}), UNCONFIRMED, TEXT.serverOld],
    ...Object.entries(refusals).flatMap(([client, refuse]) => [403, 404].map(status => [`${client} ${status}`, () => refuse(status), UNCONFIRMED, TEXT.serverMissing])),
  ];
  for (const [name, answer, label, status] of cases) {
    const ui = await open({ listModules: async () => ({ modules: [listed('robotics', { required_checks: ['unit-check'] })] }) });
    ui.connect(); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready'); assert.match(ui.cards()[0].join(' '), /unit-check/);
    const working = ui.replies.listModules; const reads = () => ui.calls.filter(([call]) => call === 'listProjectModules').length; const before = reads();
    ui.replies.listModules = answer; await ui.click('server-modules'); await ui.click('admin-return');
    assert.equal(ui.cards()[0][1], label, name); assert.ok(ui.status().startsWith(status), name); assert.equal(ui.hidden(), false);
    assert.equal(ui.cards()[1][1], 'Campaigns in this project: 1', 'the activity stays'); assert.equal(reads(), before);
    if (status === TEXT.serverMissing) assert.doesNotMatch(ui.cards()[0].join(' '), /unit-check/, name);
    ui.replies.listModules = working; await ui.click('server-modules'); assert.equal(ui.cards()[0][1], 'Ready', `${name}, then read again`);
  }
});

test('only the newest read of the server list decides, also after the Modules page was closed', async () => {
  const off = { modules: [listed('robotics', { enabled: false, active: false })] };
  const slow = deferred(); const ui = await open({}); ui.connect(); await ui.select('p1');
  ui.replies.listModules = () => slow.promise; await ui.click('server-modules'); await ui.click('admin-return');
  assert.equal(ui.cards()[0][1], 'Ready'); slow.resolve(off); await flush();
  assert.equal(ui.cards()[0][1], 'Not enabled on this server', 'the page was closed before the answer');

  // The card's own read started first and answers last.
  const own = deferred(); ui.replies.listModules = () => own.promise; await ui.select('p1');
  ui.replies.listModules = async () => off; await ui.click('server-modules');
  own.resolve({ modules: [listed('robotics')] }); await flush();
  assert.equal(ui.cards()[0][1], 'Not enabled on this server'); assert.ok(ui.status().startsWith('Last complete read'));
});

test('a server list asked for before the project list was read never overrides it', async () => {
  const on = { modules: [listed('robotics')] }; const off = { modules: [listed('robotics', { enabled: false, active: false })] };
  const ui = await open({}); ui.connect(); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready');
  const page = deferred(); ui.replies.listModules = () => page.promise; await ui.click('server-modules'); await ui.click('admin-return');
  const own = deferred(); Object.assign(ui.replies, { listModules: () => own.promise, listProjectModules: async () => ({ modules: [module('robotics', { enabled: false })] }) });
  await ui.click('project-domain-modules'); assert.equal(ui.cards()[0][1], 'Not enabled on this server');
  page.resolve(on); await flush(); assert.equal(ui.cards()[0][1], 'Not enabled on this server', 'the page asked before the project list was read');
  own.resolve(on); await flush(); assert.equal(ui.cards()[0][1], 'Ready', 'the card asked after it');
  ui.replies.listModules = async () => off; await ui.click('server-modules'); assert.equal(ui.cards()[0][1], 'Not enabled on this server', 'a later page read counts');
});

test('the server list that Refresh reads reaches the card while the projects are still being read', async () => {
  const fail = async () => { throw new Error('Control request failed (503).'); };
  const cases = [['inactive', async () => ({ modules: [listed('robotics', { active: false })] }), 'Enabled but not active on this server'],
    ['failed', fail, UNCONFIRMED], ['refused', () => refusals.desktop(403), UNCONFIRMED]];
  for (const [name, answer, label] of cases) {
    const ui = await open({}); ui.connect(); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready'); const working = ui.replies.listModules;
    const projects = deferred(); Object.assign(ui.replies, { projects: () => projects.promise, listModules: answer }); await ui.refresh();
    assert.equal(ui.cards()[0][1], label, name);
    ui.replies.listModules = working; projects.resolve({ projects: [] }); await flush(); assert.equal(ui.cards()[0][1], 'Ready', `${name}, then read again`);
  }
});

test('a server list that Refresh read for another project or connection, or before a newer list, is dropped', async () => {
  const off = { modules: [listed('robotics', { active: false })] };
  for (const change of [ui => ui.select('p2'), ui => ui.clear(), ui => ui.click('server-modules'), ui => ui.click('project-domain-modules')]) {
    const ui = await open({}); ui.connect(); await ui.select('p1'); const working = ui.replies.listModules;
    const slow = deferred(); Object.assign(ui.replies, { projects: () => new Promise(() => {}), listModules: () => slow.promise }); await ui.refresh();
    ui.replies.listModules = working; await change(ui); const before = [ui.hidden(), ui.cards(), ui.status()];
    slow.resolve(off); await flush(); assert.deepEqual([ui.hidden(), ui.cards(), ui.status()], before);
  }
});

// How each answer that contradicts Ready must show, on Desktop and Remote Web.
const contradictions = [
  ['inactive', async () => ({ modules: [listed('robotics', { active: false })] }), 'Enabled but not active on this server'],
  ['not listed', async () => ({ modules: [] }), UNCONFIRMED],
  ['failed', async () => { throw new Error('Control request failed (503).'); }, UNCONFIRMED],
  ...Object.entries(refusals).map(([client, refuse]) => [`${client} refused`, () => refuse(403), UNCONFIRMED]),
];

test('a server list asked for before the project list can withdraw Ready but not restore it', () => {
  const used = { modules: [module('robotics')] }; const campaigns = { value: { campaigns: [] } }; const list = state => ({ value: { modules: [listed('robotics', state)] } });
  const label = state => physicalAiView(state).rows[0].readiness; const late = (state, server) => physicalAiServer(state, server, { older: true });
  const again = (server, reply = used) => physicalAiStart(physicalAiFinish(physicalAiStart(null, used), server, campaigns, AT), reply);
  const ready = again(list()); assert.equal(label(ready), 'Ready'); assert.equal(label(late(ready, list())), 'Ready', 'nothing contradicts it');
  assert.equal(label(late(ready, list({ active: false }))), 'Enabled but not active on this server');
  // The project list is newer, so it still decides whether the module is installed and enabled.
  for (const state of [{ enabled: false, active: false }, { enabled: false }, { installed: false }]) assert.equal(label(late(ready, list(state))), UNCONFIRMED);
  for (const server of [{ value: { modules: [] } }, { value: {} }, { error: error(503) }, { error: error(403) }]) assert.equal(label(late(ready, server)), UNCONFIRMED);
  assert.equal(late(ready, { error: error(403) }).server, null, 'refused data is removed');
  for (const server of [list({ active: false }), { value: { modules: [] } }, { error: error(503) }, { error: error(403) }]) {
    const before = again(server); assert.notEqual(label(before), 'Ready'); assert.equal(label(late(before, list())), label(before));
    assert.equal(label(physicalAiServer(before, list())), 'Ready', 'a later read restores it');
  }
  const off = again(list(), { modules: [module('robotics', { enabled: false })] });
  assert.equal(label(late(off, list())), 'Not enabled on this server');
});

test('a first server read that fails after an older answer without details is not called a repeated one', () => {
  const start = physicalAiStart(null, { modules: [module('robotics')] }); const campaigns = { value: { campaigns: [] } };
  const status = (list, failure) => physicalAiView(physicalAiFinish(physicalAiServer(start, { value: { modules: list } }, { older: true }), { error: failure }, campaigns, AT)).status;
  for (const list of [[listed('robotics')], [listed('robotics'), listed('trading', { active: false })], [listed('robotics', { enabled: false, active: false })], []]) assert.equal(status(list, error(503)), TEXT.serverMissing);
  // Details that the older answer did show can be out of date, unless they are refused.
  for (const list of [[listed('robotics', { active: false })], [listed('robotics', { active: null, required_checks: ['unit-check'] })]]) {
    assert.equal(status(list, error(503)), TEXT.serverOld); assert.equal(status(list, error(403)), TEXT.serverMissing);
  }
});

test('a first card whose server read fails after an older positive answer says that it could not be read', async () => {
  for (const pending of [false, true]) {
    const page = deferred(); const own = deferred(); const campaigns = deferred();
    const ui = await open({ listModules: () => page.promise, recentCampaigns: () => campaigns.promise }); ui.connect();
    await ui.click('project-new'); ui.replies.listModules = () => own.promise; await ui.select('p1');
    page.resolve({ modules: [listed('robotics')] }); await flush(); assert.equal(ui.cards()[0][1], UNCONFIRMED); assert.equal(ui.status(), TEXT.reading);
    const steps = [() => own.reject(new Error('Control request failed (503).')), () => campaigns.resolve({ campaigns: [] })]; if (pending) steps.reverse();
    steps[0](); await flush(); assert.equal(ui.status(), TEXT.reading); steps[1](); await flush();
    assert.equal(ui.status(), TEXT.serverMissing); assert.deepEqual(ui.cards().map(card => card[1]), [UNCONFIRMED, TEXT.empty]);
    ui.replies.listModules = async () => ({ modules: [listed('robotics')] }); await ui.click('server-modules'); assert.equal(ui.cards()[0][1], 'Ready');
    ui.replies.listModules = async () => { throw new Error('Control request failed (503).'); }; await ui.click('server-modules');
    assert.equal(ui.status(), TEXT.serverOld, 'details that were shown can be out of date');
  }
});

test('a contradicting answer asked for before the project list withdraws Ready before the card reads again', async () => {
  // Each view asks first and answers after the project list was accepted, while the card's own read is open.
  const views = {
    'Modules page': async ui => { await ui.click('server-modules'); await ui.click('admin-return'); },
    'New project': ui => ui.click('project-new'),
    'the card itself': ui => ui.select('p1'),
  };
  const accept = { 'Domain modules': ui => ui.click('project-domain-modules'), 'opened again': ui => ui.select('p1'), Refresh: ui => ui.refresh() };
  for (const [view, ask] of Object.entries(views)) for (const [reader, read] of Object.entries(accept)) for (const [kind, answer, label] of contradictions) {
    const name = `${view}, ${reader}, ${kind}`;
    const ui = await open({ projects: async () => ({ projects: [] }), listModules: async () => ({ modules: [listed('robotics', { required_checks: ['unit-check'] })] }) });
    ui.connect(); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready');
    const slow = deferred(); ui.replies.listModules = () => slow.promise; await ask(ui);
    // Refresh waits for its own server list before it opens the project again.
    const own = deferred(); let first = reader === 'Refresh';
    ui.replies.listModules = () => { if (first) { first = false; return slow.promise; } return own.promise; };
    await read(ui); assert.equal(ui.cards()[0][1], 'Ready', name);
    slow.resolve(answer()); await flush();
    assert.equal(ui.cards()[0][1], label, name);
    if (kind.endsWith('refused')) assert.doesNotMatch(ui.cards()[0].join(' '), /unit-check/, name);
    own.resolve({ modules: [listed('robotics')] }); await flush(); assert.equal(ui.cards()[0][1], 'Ready', `${name}, then read again`);
  }
});

test('an older positive answer never brings Ready back, whichever view asked for it', async () => {
  for (const id of ['server-modules', 'project-new']) for (const [name, state, label] of [['not enabled', { enabled: false }, 'Not enabled on this server'], ['unconfirmed', {}, UNCONFIRMED]]) {
    const ui = await open({}); ui.connect(); await ui.select('p1');
    if (name === 'unconfirmed') { ui.replies.listModules = () => refusals.web(403); await ui.select('p1'); }
    const slow = deferred(); ui.replies.listModules = () => slow.promise; await ui.click(id);
    const own = deferred(); Object.assign(ui.replies, { listModules: () => own.promise, listProjectModules: async () => ({ modules: [module('robotics', state)] }) }); await ui.select('p1');
    assert.equal(ui.cards()[0][1], label); slow.resolve({ modules: [listed('robotics')] }); await flush();
    assert.equal(ui.cards()[0][1], label, `${id}, ${name}`);
    own.resolve({ modules: [listed('robotics')] }); await flush(); assert.equal(ui.cards()[0][1], 'Ready', 'the card asked after the project list');
  }
});

test('the card own server answer counts while a newer project list is still being read', async () => {
  for (const [kind, answer, label] of contradictions) {
    const ui = await open({}); ui.connect(); await ui.select('p1');
    const own = deferred(); ui.replies.listModules = () => own.promise; await ui.select('p1');
    Object.assign(ui.replies, { listModules: () => new Promise(() => {}), listProjectModules: () => new Promise(() => {}) }); await ui.click('project-domain-modules');
    own.resolve(answer()); await flush(); assert.equal(ui.cards()[0][1], label, kind);
  }
});

test('the server list that Domain modules reads reaches the card before and after the project list', async () => {
  const cases = [...contradictions, ['disabled', async () => ({ modules: [listed('robotics', { enabled: false, active: false })] }), 'Not enabled on this server', UNCONFIRMED]];
  for (const [kind, answer, label, after = label] of cases) for (const early of [true, false]) {
    const ui = await open({}); ui.connect(); await ui.select('p1'); assert.equal(ui.cards()[0][1], 'Ready');
    const server = deferred(); const project = deferred(); const own = deferred(); let first = true;
    Object.assign(ui.replies, { listProjectModules: () => project.promise, listModules: () => { if (first) { first = false; return server.promise; } return own.promise; } });
    await ui.click('project-domain-modules');
    const steps = [() => server.resolve(answer()), () => project.resolve({ modules: [module('robotics')] })]; if (!early) steps.reverse();
    steps[0](); await flush(); assert.equal(ui.cards()[0][1], early ? label : 'Ready', `${kind}, first answer`);
    steps[1](); await flush(); assert.equal(ui.cards()[0][1], after, `${kind}, both answers`);
    own.resolve({ modules: [listed('robotics')] }); await flush(); assert.equal(ui.cards()[0][1], 'Ready', `${kind}, then read again`);
  }
});

test('the server list that the New project dialog reads reaches the card', async () => {
  const cases = [...contradictions, ['disabled', async () => ({ modules: [listed('robotics', { enabled: false, active: false })] }), 'Not enabled on this server']];
  for (const [kind, answer, label] of cases) {
    const ui = await open({}); ui.connect(); await ui.select('p1'); const working = ui.replies.listModules;
    ui.replies.listModules = answer; await ui.click('project-new'); assert.equal(ui.cards()[0][1], label, kind);
    ui.replies.listModules = working; await ui.click('project-new'); assert.equal(ui.cards()[0][1], 'Ready', `${kind}, then read again`);
  }
});

test('a server list that a dialog read for another project or connection, or before a newer list, is dropped', async () => {
  const off = { modules: [listed('robotics', { active: false })] };
  for (const id of ['project-new', 'project-domain-modules']) for (const change of [ui => ui.select('p2'), ui => ui.clear(), ui => ui.click('server-modules')]) for (const settle of ['resolve', 'reject']) {
    const ui = await open({}); ui.connect(); await ui.select('p1'); const working = ui.replies.listModules; const slow = deferred(); let first = true;
    ui.replies.listModules = () => { if (first) { first = false; return slow.promise; } return working(); };
    await ui.click(id); await change(ui); const before = [ui.hidden(), ui.cards(), ui.status()];
    slow[settle](settle === 'resolve' ? off : new Error('Control request failed (503).')); await flush();
    assert.deepEqual([ui.hidden(), ui.cards(), ui.status()], before, id);
  }
  // The other project's own read is still open, so only the change of project settles the old one.
  const ui = await open({}); ui.connect(); await ui.select('p1');
  const slow = deferred(); ui.replies.listModules = () => slow.promise; await ui.click('project-new');
  ui.replies.listModules = () => new Promise(() => {}); await ui.select('p2'); slow.resolve(off); await flush();
  assert.equal(ui.cards()[0][1], UNCONFIRMED);
});

test('every read of the server list in the renderer updates the card', () => {
  assert.equal(read('renderer.mjs').split('api.listModules(').length - 1, 1, 'use readServerModules');
});

test('a Modules page answer from another project or connection does not reach the card', async () => {
  for (const change of [ui => ui.select('p2'), ui => ui.clear()]) for (const settle of ['resolve', 'reject']) {
    const ui = await open({}); ui.connect(); await ui.select('p1'); const working = ui.replies.listModules;
    const slow = deferred(); ui.replies.listModules = () => slow.promise; await ui.click('server-modules');
    ui.replies.listModules = working; await change(ui); const before = [ui.hidden(), ui.cards(), ui.status()];
    slow[settle](settle === 'resolve' ? { modules: [] } : new Error('Control request failed (503).')); await flush();
    assert.deepEqual([ui.hidden(), ui.cards(), ui.status()], before);
  }
});

test('a project module list that fails because the session ended clears the project', async () => {
  const lost = async () => { throw new Error('Connection changed.'); };
  for (const answer of [() => refusals.desktop(401), () => refusals.web(403), lost]) for (const earlier of [true, false]) {
    const ui = await open({}); if (earlier) await ui.select('p1');
    ui.replies.listProjectModules = () => { ui.replies.status = async () => null; return answer(); };
    await ui.select('p1');
    assert.equal(ui.hidden(), true); assert.deepEqual(ui.cards(), []);
    assert.equal(ui.text('connection-status'), 'Not connected'); assert.equal(ui.text('project-title'), 'Start with a question.');
    assert.match(ui.text('notice'), /The connection ended/);
  }
  // A refusal or a failure that leaves the session open keeps the project, also when the status is unknown.
  for (const status of [undefined, async () => { throw new Error('No answer.'); }]) {
    const ui = await open({}); await ui.select('p1'); if (status) ui.replies.status = status;
    ui.replies.listProjectModules = () => refusals.desktop(404); await ui.select('p1');
    assert.equal(ui.text('project-title'), 'p1'); assert.equal(ui.hidden(), true);
  }
});

// Campaigns of one module, and the way from its card to them.
const DIGEST = index => String(index).padStart(64, '0');
const recorded = (index, status, state = {}) => ({ ...campaign(`c${index}`, status), spec_digest: DIGEST(index), updated_at: AT, ...state });
const detail = (index, module_id, state = {}) => ({ id: `c${index}`, project_id: 'p1', spec_digest: DIGEST(index), spec: { module_id }, ...state });
const withCampaigns = (list, names = ['robotics']) => physicalAiFinish(physicalAiStart(null, { modules: names.map(name => module(name)) }), { value: { modules: names.map(name => listed(name)) } }, { value: { campaigns: list } }, AT);
const attribute = (state, moduleOf) => physicalAiAttributed(physicalAiUnattributed(state).reduce((next, item) => physicalAiCampaignModule(next, item, 'p1', { value: detail(Number(item.id.slice(1)), moduleOf(item.id)) }), state));
const rowsOf = state => physicalAiView(state, { formatTime }).rows;

test('every known status belongs to one plain group, and an unknown one is not guessed', () => {
  const statuses = ['running', 'stopping', 'cancel_requested', 'submitted', 'paused_delegation_lapsed', 'succeeded', 'failed', 'blocked', 'stopped', 'cancelled', 'new_status'];
  const lines = activityLines(summarizeCampaigns({ campaigns: statuses.map((status, index) => recorded(index, status)) }));
  assert.ok(lines.includes('Overview: 3 active · 2 waiting for approval · 1 completed · 2 failed or blocked · 2 stopped or cancelled · 1 in another state'));
});

test('a page that may not be the last one says that its counts are no all-time totals', () => {
  const lines = (count, extra) => activityLines(summarizeCampaigns({ campaigns: Array.from({ length: count }, (_, index) => recorded(index, 'running')), ...extra }));
  assert.ok(!lines(49).includes(TEXT.truncated)); assert.ok(!lines(49, { next_offset: null }).includes(TEXT.truncated));
  assert.equal(lines(50)[1], TEXT.truncated); assert.equal(lines(3, { next_offset: 3 })[1], TEXT.truncated);
});

test('the latest activity is the last recorded change, dated against the read of the campaigns', () => {
  const line = (list, readAt = '2026-01-10T00:00:00Z') => activityLines(summarizeCampaigns({ campaigns: list }, 50, readAt), { formatTime }).find(text => text.startsWith('Latest activity'));
  const changed = updated_at => [recorded(1, 'running', { updated_at })];
  assert.equal(line([recorded(2, 'submitted', { updated_at: '2026-01-07T00:00:00Z' }), recorded(1, 'running', { updated_at: '2026-01-08T00:00:00+00:00' })]),
    'Latest activity: <2026-01-08T00:00:00+00:00>, 2 days before this was read (running)', 'an older campaign can have changed last');
  for (const [time, age] of [['2026-01-09T23:59:30Z', 'less than a minute'], ['2026-01-09T23:59:00Z', '1 minute'], ['2026-01-09T23:01:00Z', '59 minutes'], ['2026-01-09T23:00:00Z', '1 hour'], ['2026-01-09T00:00:01Z', '23 hours'], ['2026-01-09T00:00:00Z', '1 day']]) {
    assert.equal(line(changed(time)), `Latest activity: <${time}>, ${age} before this was read (running)`);
  }
  assert.equal(line(changed('2026-01-10T00:05:00Z')), 'Latest activity: <2026-01-10T00:05:00Z> (running)', 'clocks that disagree give no age');
  assert.equal(line(changed(AT), null), `Latest activity: <${AT}> (running)`);
  assert.equal(line(changed('soon')), `Latest activity: <${AT}>, 7 days before this was read (running)`, 'the submission when no change is recorded');
  assert.equal(line([recorded(1, 'running', { updated_at: null, created_at: 5 })]), 'Latest activity: not recorded');
});

test('a module counts only the campaigns whose spec names it', () => {
  const list = [recorded(4, 'running'), recorded(3, 'succeeded', { updated_at: '2026-01-05T00:00:00Z' }), recorded(2, 'failed'), recorded(1, 'succeeded')];
  const state = withCampaigns(list, ['materials', 'robotics', 'worldsim']);
  assert.ok(rowsOf(state).every(row => row.campaigns.join() === TEXT.moduleReading && row.latestCampaign === null), 'nothing is claimed before the specs are read');
  const [materials, robotics, worldsim] = rowsOf(attribute(state, id => ({ c4: 'tessera.robotics', c3: 'tessera.robotics', c2: 'tessera.trading', c1: null })[id]));
  assert.deepEqual(robotics.campaigns, ['Campaigns that use this module: 2', 'Overview: 1 active · 1 completed', 'Latest activity: <2026-01-05T00:00:00Z> (succeeded)']);
  assert.equal(robotics.latestCampaign, 'c3');
  for (const row of [materials, worldsim]) { assert.deepEqual(row.campaigns, ['Campaigns that use this module: 0']); assert.equal(row.latestCampaign, null); }
  assert.deepEqual(rowsOf(withCampaigns([]))[0].campaigns, [TEXT.moduleNone]);
  assert.deepEqual(rowsOf(withCampaigns([null]))[0].campaigns, [], 'unusable records are not an empty project');
});

test('only the ten newest campaigns are checked, once for each spec, and the row says so', () => {
  const state = withCampaigns(Array.from({ length: 12 }, (_, index) => recorded(12 - index, 'running', index === 1 ? { spec_digest: DIGEST(12) } : {})));
  assert.deepEqual(physicalAiUnattributed(state).map(item => item.id), ['c12', 'c10', 'c9', 'c8', 'c7', 'c6', 'c5', 'c4', 'c3']);
  const done = attribute(state, id => (id === 'c12' ? 'tessera.robotics' : null));
  assert.deepEqual(rowsOf(done)[0].campaigns.slice(0, 2), ['Campaigns that use this module: 2 of the 10 recent campaigns checked', 'Overview: 2 active']);
  assert.equal(rowsOf(done)[0].campaigns.at(-1), TEXT.moduleTruncated);
  assert.deepEqual(physicalAiUnattributed(done), []);
});

test('an unusable answer about a campaign gives it to no module, and a refusal removes what was known', () => {
  const state = withCampaigns([recorded(2, 'running'), recorded(1, 'running')]); const [second, first] = physicalAiUnattributed(state);
  for (const value of [null, {}, detail(1, 'tessera.robotics'), detail(2, 'tessera.robotics', { project_id: 'p2' }), detail(2, 'tessera.robotics', { spec_digest: DIGEST(9) }), detail(2, 7), detail(2, ''), detail(2, null, { spec: null })]) {
    assert.equal(physicalAiCampaignModule(state, second, 'p1', { value }), state);
  }
  const one = physicalAiCampaignModule(state, second, 'p1', { value: detail(2, 'tessera.robotics') });
  const lines = next => rowsOf(physicalAiAttributed(next))[0].campaigns;
  assert.deepEqual(lines(one).filter(line => /module/.test(line)), ['Campaigns that use this module: 1 of the 1 recent campaign checked', 'The module of 1 recent campaign could not be read.']);
  assert.deepEqual(lines(physicalAiCampaignModule(one, first, 'p1', { error: error(503) })), lines(one));
  for (const status of [401, 403, 404]) assert.deepEqual(lines(physicalAiCampaignModule(one, first, 'p1', { error: error(status) })), ['The module of 2 recent campaigns could not be read.']);
  const again = physicalAiStart(one, one.used);
  assert.deepEqual(physicalAiFinish(again, { value: { modules: [] } }, { error: error(403) }, AT).modules, {}, 'a refused campaign list removes it too');
  assert.deepEqual(rowsOf(physicalAiFinish(again, { value: { modules: [] } }, { error: error(408) }, AT))[0].campaigns, lines(one), 'a transient failure keeps it');
});

const reads = ui => ui.calls.filter(([name]) => name === 'campaignModule').map(call => call[2]);
const robotics = async (_id, id) => detail(Number(id.slice(1)), 'tessera.robotics');
test('each card names its own campaigns, reads each spec once and opens them', async () => {
  const list = [recorded(2, 'running'), recorded(1, 'failed', { updated_at: '2026-01-05T00:00:00Z' })];
  const ui = await open({ recentCampaigns: async () => ({ campaigns: list }), campaignModule: robotics, campaigns: async () => ({ campaigns: [] }) });
  await ui.select('p1'); assert.deepEqual(reads(ui), ['c2', 'c1']);
  assert.ok(ui.cards()[0].includes('Campaigns that use this module: 2')); assert.ok(ui.cards()[0].includes('Overview: 1 active · 1 failed or blocked'));
  list.unshift(recorded(3, 'submitted')); await ui.select('p1');
  assert.deepEqual(reads(ui), ['c2', 'c1', 'c3'], 'only the new campaign is read'); assert.ok(ui.cards()[0].includes('Campaigns that use this module: 3'));
  assert.deepEqual(ui.buttons().map(node => node.textContent), ['Open latest Robotics campaign', 'Open project campaigns']);
  const opened = () => ui.calls.filter(([name]) => name === 'campaign').map(call => call[2]);
  ui.buttons()[1].listeners.click(); await flush();
  assert.equal(ui.text('workspace-view-title'), 'Campaigns & approvals'); assert.deepEqual(opened(), []);
  ui.buttons()[0].listeners.click(); await flush(); assert.deepEqual(opened(), ['c1'], 'the one that changed last');
});

test('reading the specs ends at a refusal, a second failure or another project', async () => {
  const campaigns = [4, 3, 2, 1].map(index => recorded(index, 'running')); const recentCampaigns = async () => ({ campaigns });
  const refused = await open({ recentCampaigns, campaignModule: async (_id, id) => (id === 'c4' ? detail(4, 'tessera.robotics') : { ok: false, status: 404, message: 'x' }) });
  await refused.select('p1'); assert.deepEqual(reads(refused), ['c4', 'c3']); assert.ok(refused.cards()[0].includes('The module of 4 recent campaigns could not be read.'));
  const failing = await open({ recentCampaigns, campaignModule: async () => { throw error(408); } });
  await failing.select('p1'); assert.deepEqual(reads(failing), ['c4', 'c3']); assert.equal(failing.cards()[0][1], 'Ready', 'readiness does not depend on it');
  failing.replies.campaignModule = robotics; await failing.select('p1'); assert.ok(failing.cards()[0].includes('Campaigns that use this module: 4'), 'a later read tries again');
  const late = deferred(); const ui = await open({ recentCampaigns, campaignModule: () => late.promise, listProjectModules: async (_id, project) => ({ modules: [module(project === 'p1' ? 'robotics' : 'worldsim')] }) });
  await ui.select('p1'); assert.ok(ui.cards()[0].includes(TEXT.moduleReading)); ui.replies.campaignModule = async () => new Promise(() => {});
  await ui.select('p2'); late.resolve(detail(4, 'tessera.robotics')); await flush();
  assert.equal(ui.cards()[0][0], 'World simulation'); assert.ok(ui.cards()[0].includes(TEXT.moduleReading)); assert.deepEqual(reads(ui), ['c4', 'c4'], 'the earlier project is read no further');
  ui.clear(); assert.equal(ui.hidden(), true);
});

test('a card that is written again keeps the keyboard focus on its button', async () => {
  const late = deferred(); const ui = await open({ campaignModule: () => late.promise, recentCampaigns: async () => ({ campaigns: [recorded(1, 'running')] }) });
  await ui.select('p1'); ui.document.activeElement = ui.buttons()[0]; let focused = null;
  Element.prototype.focus = function () { focused = this; };
  try { late.resolve(detail(1, 'tessera.robotics')); await flush(); } finally { Element.prototype.focus = () => {}; }
  assert.equal(focused, ui.buttons()[1]); assert.equal(focused.textContent, 'Open project campaigns');
});
