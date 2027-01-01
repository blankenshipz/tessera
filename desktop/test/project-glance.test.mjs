import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import { createAgentsView } from '../agents.mjs';
import { createCampaignsView } from '../campaigns.mjs';
import { createHealthView } from '../health.mjs';
import { createInboxPanel } from '../inbox.mjs';
import { createLastProject } from '../last-project.mjs';
import * as mcpConnectors from '../mcp-connectors.mjs';
import * as planTerms from '../plan-terms.mjs';
import * as rules from '../project-create.mjs';
import { createProjectGlance, GLANCE_CONNECTIONS, GLANCE_TEXT as TEXT, glanceParts, glanceView, mergeGlance, summarizeConnectors, summarizeModules, summarizeWaiting } from '../project-glance.mjs';
import { createTradingView } from '../trading.mjs';

const read = name => readFileSync(new URL(`../${name}`, import.meta.url), 'utf8');
const html = read('index.html');
const AT = '2026-01-02T03:04:05.000Z'; const LATER = '2026-01-02T04:00:00.000Z';
const formatTime = value => `<${value}>`;
const ALL = ['level', 'modules', 'inbox', 'agents', 'connectors'];
const ROOT = { role: 'human', kind: 'local_owner' }; const ENROLLED = { role: 'human', kind: 'human_session' }; const AGENT = { role: 'agent', kind: 'agent' };
const module = (name, state = {}) => ({ module_id: `tessera.${name}`, installed: true, enabled: true, ...state });
const link = (id, state = 'active', more = {}) => ({ connection_id: id, connector_id: 'hub', state, external_account_label: 'secret-label', ...more });
const agent = (name, state) => ({ agent: name, paused: false, killed: false, reported_at: new Date().toISOString(), status: { state } });
const summaries = (changes = {}) => ({ level: { configured: 'escalation', effective: 'escalation', downgrades: [] }, modules: { names: ['Trading'], other: 0, unusable: 0 },
  inbox: { total: 2, partial: false }, agents: { total: 3, running: 1, waiting: 0, stale: 0, partial: false }, connectors: { total: 1, active: 1, attention: 0, malformed: 0, partial: false }, ...changes });
const shown = (changes, names = ALL) => glanceView(mergeGlance(null, summaries(changes), AT), names, { formatTime });
const tile = (view, name) => view.tiles.find(item => item.name === name);

test('each tile says its part in plain words, and only three lead somewhere', () => {
  const view = shown();
  assert.deepEqual(view.tiles.map(item => [item.title, item.value, item.target]), [['Involvement level', 'Escalation', null], ['Domain modules', 'Trading', null],
    ['Open escalations', '2 waiting', 'Inbox & involvement'], ['Hosted agents', '1 running of 3', 'Hosted agents'], ['External connectors', '1 active', 'MCP Connectors']]);
  assert.equal(view.status, `Read at <${AT}>.`);
  for (const [level, words] of [['hands_on', 'Hands-on'], ['autonomous', 'Autonomous'], ['<b>odd</b>', 'Not recognized']]) assert.equal(tile(shown({ level: { configured: level, effective: level } }), 'level').value, words);
  assert.equal(tile(shown({ level: { configured: 'autonomous', effective: 'hands_on' } }), 'level').note, 'Set to Autonomous, but lowered.');
  const attention = shown({ agents: { total: 2, running: 0, waiting: 1, stale: 1, partial: false }, connectors: { total: 3, active: 1, attention: 2, partial: false } });
  assert.equal(tile(attention, 'agents').note, '1 waiting on an unknown outcome. 1 not reporting lately.'); assert.equal(tile(attention, 'connectors').value, '1 active · 2 need attention');
  assert.equal(tile(attention, 'connectors').attention, true); assert.equal(tile(view, 'connectors').attention, false);
});

test('modules are named in a fixed order, and an unknown one is only counted', () => {
  const found = summarizeModules({ modules: [module('worldsim'), module('robotics', { enabled: false }), module('trading'), module('materials'), { module_id: 'private.thing' }] });
  assert.deepEqual(found, { names: ['Trading', 'Materials science', 'Robotics', 'World simulation'], other: 1, unusable: 1 });
  const item = tile(shown({ modules: found }), 'modules');
  assert.equal(item.value, 'Trading, Materials science, Robotics, World simulation, 1 other'); assert.equal(item.note, '1 cannot be used on this server now.');
  for (const odd of [null, {}, { modules: 'x' }, { modules: [null] }]) assert.throws(() => summarizeModules(odd));
});

test('an empty project says so, but not when a count may be too low', () => {
  const none = { modules: summarizeModules({ modules: [] }), inbox: { total: 0, partial: false }, agents: { total: 0, running: 0, waiting: 0, stale: 0, partial: false }, connectors: summarizeConnectors({ connections: [], next_offset: null }) };
  const view = shown(none);
  assert.equal(view.status, `${TEXT.empty} Read at <${AT}>.`); assert.deepEqual(view.tiles.map(item => item.value), ['Escalation', 'None', 'Nothing waiting', 'None', 'None']);
  const unsure = shown({ ...none, inbox: { total: 0, partial: true } });
  assert.equal(tile(unsure, 'inbox').value, 'None found'); assert.equal(unsure.status, `Read at <${AT}>.`);
});

test('counts say "at least" when more records exist than were read', () => {
  const links = count => Array.from({ length: count }, (_, index) => link(`c${index}`));
  assert.equal(summarizeConnectors({ connections: links(2), next_offset: 2 }).partial, true);
  assert.equal(summarizeConnectors({ connections: links(GLANCE_CONNECTIONS), next_offset: null }).partial, false, 'a full page can be the last one');
  assert.equal(summarizeConnectors({ connections: links(GLANCE_CONNECTIONS) }).partial, true); assert.equal(summarizeConnectors({ connections: links(3) }).partial, false);
  assert.equal(summarizeWaiting({ counts: { total: 4 }, sources_unavailable: ['campaigns'] }).partial, true);
  for (const odd of [null, {}, { counts: { total: '4' } }, { counts: { total: -1 } }]) assert.throws(() => summarizeWaiting(odd));
  const view = shown({ inbox: { total: 4, partial: true }, agents: { total: 200, running: 7, waiting: 0, stale: 0, partial: true }, connectors: summarizeConnectors({ connections: links(2), next_offset: 2 }) });
  assert.deepEqual(['inbox', 'agents', 'connectors'].map(name => tile(view, name).value), ['at least 4 waiting', 'at least 7 running of at least 200', 'at least 2 active']);
});

test('only counts leave a connection record', () => {
  const found = summarizeConnectors({ connections: [link('a'), link('b', 'reauth_required'), link('c', 'revoked'), link('d', 'active', { pending_flow: { flow_id: 'f' } }), null], next_offset: null });
  assert.deepEqual(found, { total: 5, active: 2, malformed: 1, attention: 2, partial: true }); assert.doesNotMatch(JSON.stringify(shown({ connectors: found })), /secret-label|hub/);
  assert.throws(() => summarizeConnectors({}));
});

test('a failed part keeps its last value as possibly out of date, or is called not known', () => {
  const first = mergeGlance(null, { ...summaries(), agents: null }, AT); const view = glanceView(first, ALL, { formatTime });
  assert.equal(view.status, TEXT.partial); assert.deepEqual([tile(view, 'agents').value, tile(view, 'agents').note], ['Not known', TEXT.missing]);
  const again = glanceView(mergeGlance(first, { inbox: null, agents: summaries().agents }, LATER), ALL, { formatTime });
  assert.equal(tile(again, 'inbox').value, '2 waiting'); assert.equal(tile(again, 'inbox').note, `Read at <${AT}>; may be out of date.`); assert.equal(tile(again, 'agents').value, '1 running of 3');
  assert.deepEqual(glanceView(mergeGlance(null, Object.fromEntries(ALL.map(name => [name, null])), AT), ALL), { status: TEXT.failed, tiles: [] });
});

test('the identity decides which tiles exist', () => {
  assert.deepEqual(glanceParts(ROOT), ALL); assert.deepEqual(glanceParts(ENROLLED), ALL);
  // The MCP routes need to know that this is the owner or an enrolled person.
  assert.deepEqual(glanceParts({ role: 'human' }), ['level', 'modules', 'inbox', 'agents']);
  for (const other of [AGENT, { role: 'agent', kind: 'local_owner' }, null]) assert.deepEqual(glanceParts(other), ['modules']);
});

test('the strip is a labelled region at the top of the default view, and its status is announced', () => {
  const start = html.indexOf('<section id="project-glance"'); const strip = html.slice(start, html.indexOf('</section>', start));
  assert.match(html, /<div data-workspace-view="experiments">\s*<section id="project-glance"[^>]*aria-labelledby="project-glance-heading" hidden>/);
  assert.match(strip, /<h2 id="project-glance-heading">Project at a glance<\/h2>/); assert.match(strip, /<p id="project-glance-status"[^>]*role="status">/); assert.doesNotMatch(strip, /<form|<input/);
  assert.match(read('style.css'), /\.glance-tiles \{[^}]*repeat\(auto-fit, minmax\(min\(136px, 100%\), 1fr\)\)/);
});

// Run the whole renderer against a small document.
class Element {
  constructor(tagName = '') { Object.assign(this, { tagName, children: [], listeners: {}, dataset: {}, attributes: {}, fields: {}, hidden: false, disabled: false, textContent: '', value: '', isConnected: true }); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  contains(node) { return this === node || this.children.some(child => child.contains?.(node)); }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  querySelector() { return this.submit ??= new Element(); }
  focus() { this.focused = true; } reset() {} close() { this.open = false; } showModal() { this.open = true; }
}
const flush = async () => { for (let i = 0; i < 14; i++) await new Promise(resolve => setImmediate(resolve)); };
const deferred = () => { const made = {}; made.promise = new Promise((resolve, reject) => Object.assign(made, { resolve, reject })); return made; };
const ok = value => ({ ok: true, value });
const refusal = status => ({ ok: false, status, code: null, sent: true });
const failed = status => Object.assign(new Error(`Control request failed (${status}).`), { httpStatus: status });
const inbox = total => ok({ items: [], next_cursor: null, counts: { total, overdue: 0 }, sources_unavailable: [] });
const level = (projectId, name = 'escalation') => ok({ project_id: projectId, configured_level: name, effective_level: name, scopes: [], downgrades: [] });

async function open(overrides = {}, identity = ROOT) {
  const nodes = new Map(); const get = id => { if (!nodes.has(id)) nodes.set(id, Object.assign(new Element(), { id, hidden: id === 'project-glance' })); return nodes.get(id); };
  const calls = []; const session = { state: { id: 'c1', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online', principalId: 'me', ...identity } };
  const replies = { status: async () => session.state, connect: async () => session.state, commandId: async () => 'key', recovery: async () => ({ state: 'active', recovery_hold: false }),
    listModules: async () => ({ modules: [] }), listProjectModules: async () => ({ modules: [module('trading')] }), ownerInbox: async () => inbox(2), involvement: async (_id, projectId) => level(projectId),
    hostedAgents: async () => ({ agents: [agent('a', 'running'), agent('b', 'idle')] }), listMcpConnections: async () => ({ connections: [link('x')], next_offset: null }), operatorHealth: async () => ({ alerts: [] }), ...overrides };
  // Unrelated panels get an empty reply and may report themselves unavailable.
  const api = new Proxy(replies, { get: (target, name) => (...args) => { calls.push([name, ...args]); return target[name] ? target[name](...args) : Promise.resolve({
    projects: [], tasks: [], workers: [], events: [], threads: [], messages: [], artifacts: [], decisions: [], experiments: [], remote_workflows: [], studies: [], turns: [], proposals: [], conversation: null }); } });
  const panels = [...html.matchAll(/data-workspace-view="([^"]+)"/g)].map(match => { const panel = get(`panel-${match[1]}`); panel.dataset.workspaceView = match[1]; return panel; });
  const context = vm.createContext({ window: { tessera: api }, ...rules, ...planTerms, ...mcpConnectors, createAgentsView, createCampaignsView, createHealthView, createInboxPanel, createProjectGlance, createTradingView,
    createLastProject: () => createLastProject(() => undefined), TextDecoder, Uint8Array, FormData: class { get() { return 'x'; } },
    document: { activeElement: null, getElementById: get, createElement: tag => new Element(tag), createComment: () => ({ remove() {} }), querySelector: get,
      querySelectorAll: selector => selector === '[data-workspace-view]' ? panels : [] } });
  vm.runInContext(`${read('renderer.mjs').replace(/^import .*;\n/gm, '')}\nglobalThis.hooks = { selectProject, clearContext };`, context);
  await flush(); get('connection-form').listeners.submit({ target: get('connection-form'), preventDefault() {} }); await flush(); calls.length = 0;
  const boxes = () => get('project-glance-tiles').children.map(item => item.children[0]);
  return { calls, replies, session, get, named: name => calls.filter(call => call[0] === name), hidden: () => get('project-glance').hidden, status: () => get('project-glance-status').textContent, boxes,
    tiles: () => Object.fromEntries(boxes().map(box => [box.children[0].textContent, box.children[1].textContent])), notes: () => boxes().map(box => box.children[2].textContent),
    press: async title => { boxes().find(box => box.children[0].textContent === title).listeners.click(); await flush(); },
    click: async id => { void get(id).listeners.click(); await flush(); }, clear: () => context.hooks.clearContext(),
    select: async id => { void context.hooks.selectProject({ id, name: id }).catch(() => {}); await flush(); } };
}
const GOOD = { 'Involvement level': 'Escalation', 'Domain modules': 'Trading', 'Open escalations': '2 waiting', 'Hosted agents': '1 running of 2', 'External connectors': '1 active' };

test('selecting a project fills the strip and sends each read once', async () => {
  const ui = await open(); assert.equal(ui.hidden(), true);
  await ui.select('p1'); assert.equal(ui.hidden(), false); assert.deepEqual(ui.tiles(), GOOD); assert.match(ui.status(), /^Read at /);
  for (const name of ['ownerInbox', 'involvement', 'listProjectModules', 'hostedAgents', 'listMcpConnections']) assert.equal(ui.named(name).length, 1, name);
  assert.deepEqual(ui.boxes().map(box => box.tagName), ['div', 'div', 'button', 'button', 'button']); assert.ok(ui.boxes().slice(2).every(box => box.type === 'button'));
  assert.equal(ui.boxes()[2].attributes['aria-label'], 'Open escalations: 2 waiting. Open Inbox & involvement.');
  ui.clear(); assert.equal(ui.hidden(), true); assert.deepEqual(ui.tiles(), {});
});

test('the tiles open their views, and take the keyboard focus there', async () => {
  const ui = await open(); await ui.select('p1');
  await ui.press('Open escalations'); assert.equal(ui.get('panel-inbox').hidden, false); assert.equal(ui.get('main-content').focused, true);
  await ui.click('view-experiments'); await ui.press('Hosted agents'); assert.equal(ui.get('panel-agents').hidden, false);
  await ui.click('view-experiments'); await ui.press('External connectors'); assert.equal(ui.get('admin-workspace').hidden, false); assert.equal(ui.get('workspace-view-title').textContent, 'Administration');
  assert.equal(ui.get('admin-mcp-connectors').attributes['aria-pressed'], 'true');
});

test('the strip reads until every part has answered, then shows all of them together', async () => {
  const agents = deferred(); const ui = await open({ hostedAgents: () => agents.promise });
  await ui.select('p1'); assert.equal(ui.status(), TEXT.reading); assert.deepEqual(ui.tiles(), {});
  agents.resolve({ agents: [] }); await flush(); assert.deepEqual(ui.tiles(), { ...GOOD, 'Hosted agents': 'None' });
});

test('a timeout or a server error keeps the last values, marked as possibly out of date', async () => {
  const ui = await open(); await ui.select('p1'); const before = ui.boxes();
  Object.assign(ui.replies, { ownerInbox: async () => refusal(408), hostedAgents: async () => { throw failed(408); }, listMcpConnections: async () => { throw failed(503); }, listProjectModules: async () => { throw failed(500); } });
  await ui.select('p1'); assert.deepEqual(ui.tiles(), GOOD); assert.equal(ui.status(), TEXT.partial);
  assert.deepEqual(ui.notes().map(note => note.includes('may be out of date')), [false, true, true, true, true]);
  assert.ok(ui.boxes().every((box, index) => box === before[index]), 'the buttons stay, and the keyboard focus with them');
  // When neither the inbox nor the level can be read, the reads that could end the connection are not sent.
  ui.replies.involvement = async () => refusal(null); ui.calls.length = 0;
  await ui.select('p1'); assert.deepEqual(ui.tiles(), GOOD); assert.equal(ui.named('hostedAgents').length + ui.named('listMcpConnections').length, 0);
  const first = await open({ hostedAgents: async () => { throw failed(408); } }); await first.select('p1'); assert.equal(first.tiles()['Hosted agents'], 'Not known'); assert.equal(first.tiles()['Open escalations'], '2 waiting');
});

test('a refused read clears every value, whichever part it was for', async () => {
  for (const status of [401, 403, 404]) for (const name of ['ownerInbox', 'involvement', 'hostedAgents', 'listMcpConnections', 'listProjectModules']) {
    const ui = await open(); await ui.select('p1');
    ui.replies[name] = async () => { if (['ownerInbox', 'involvement'].includes(name)) return refusal(status); throw failed(status); };
    await ui.select('p1'); assert.deepEqual(ui.tiles(), {}, `${name} ${status}`); assert.equal(ui.status(), TEXT.refused, `${name} ${status}`);
  }
  const ui = await open({ ownerInbox: async () => refusal(403), involvement: async () => refusal(403) }); await ui.select('p1');
  assert.equal(ui.named('hostedAgents').length + ui.named('listMcpConnections').length, 0, 'an identity without owner access never asks for the rest');
  Object.assign(ui.replies, { ownerInbox: async () => inbox(2), involvement: async (_id, projectId) => level(projectId) });
  await ui.select('p1'); assert.deepEqual(ui.tiles(), GOOD, 'Refresh starts again');
});

test('a refusal that ended the connection reaches the workspace', async () => {
  const ui = await open(); ui.replies.hostedAgents = async () => { ui.session.state = null; throw failed(403); };
  await ui.select('p1'); assert.equal(ui.hidden(), true); assert.deepEqual(ui.tiles(), {}); assert.equal(ui.get('project-title').textContent, 'Start with a question.');
});

test('a read that was replaced changes nothing, not even the parts that had answered', async () => {
  const ui = await open(); await ui.select('p1'); const slow = deferred();
  Object.assign(ui.replies, { ownerInbox: async () => inbox(9), hostedAgents: () => slow.promise });
  await ui.select('p1'); assert.deepEqual(ui.tiles(), GOOD); assert.equal(ui.status(), TEXT.refreshing);
  Object.assign(ui.replies, { ownerInbox: async () => refusal(408), hostedAgents: async () => { throw failed(408); } });
  await ui.select('p1'); assert.equal(ui.tiles()['Open escalations'], '2 waiting', 'the count of the cancelled read was never applied');
  slow.resolve({ agents: [] }); await flush(); assert.equal(ui.tiles()['Hosted agents'], '1 running of 2');
});

test('answers for an earlier project or connection are dropped', async () => {
  const slow = deferred(); const ui = await open({ hostedAgents: (_id, projectId) => projectId === 'slow' ? slow.promise : Promise.resolve({ agents: [] }) });
  await ui.select('p1'); await ui.select('slow'); assert.deepEqual(ui.tiles(), {}, 'nothing of the earlier project stays'); assert.equal(ui.status(), TEXT.reading);
  await ui.select('p2'); slow.reject(failed(404)); await flush(); assert.equal(ui.tiles()['Hosted agents'], 'None');
  const late = deferred(); ui.replies.hostedAgents = () => late.promise;
  await ui.select('p1'); ui.clear(); late.resolve({ agents: [agent('a', 'running')] }); await flush(); assert.equal(ui.hidden(), true); assert.deepEqual(ui.tiles(), {});
});

test('a credential that is not a person asks for the modules only', async () => {
  const ui = await open({}, AGENT); await ui.select('p1');
  assert.deepEqual(ui.tiles(), { 'Domain modules': 'Trading' });
  for (const name of ['ownerInbox', 'involvement', 'hostedAgents', 'listMcpConnections']) assert.equal(ui.named(name).length, 0, name);
});

test('an enrolled person sees the same tiles, and no read is for the root owner alone', async () => {
  const ui = await open({}, ENROLLED); await ui.select('p1'); assert.deepEqual(ui.tiles(), GOOD);
  assert.equal(ui.calls.some(([name]) => ['listProjectMcpCalls', 'adminWorkspace', 'adminAudit'].includes(name)), false);
});

test('the open inbox and agents views share their reads, and a later one updates its tile', async () => {
  const ui = await open(); await ui.select('p1'); await ui.press('Hosted agents'); ui.calls.length = 0;
  await ui.select('p1'); assert.equal(ui.named('hostedAgents').length, 1, 'the view and the strip read the agents once');
  await ui.click('view-experiments'); ui.replies.ownerInbox = async () => inbox(0); await ui.press('Open escalations');
  assert.equal(ui.tiles()['Open escalations'], 'Nothing waiting'); assert.equal(ui.tiles()['Hosted agents'], '1 running of 2');
  ui.replies.ownerInbox = async () => refusal(403); await ui.click('view-inbox'); assert.equal(ui.status(), TEXT.refused); assert.deepEqual(ui.tiles(), {});
});

test('a Refresh that fails before the project is read again marks the strip as old', async () => {
  const ui = await open(); await ui.select('p1'); ui.replies.projects = async () => { throw failed(503); };
  await ui.click('refresh'); assert.deepEqual(ui.tiles(), GOOD); assert.equal(ui.status(), TEXT.partial); assert.ok(ui.notes().every(note => note.includes('may be out of date')));
});
