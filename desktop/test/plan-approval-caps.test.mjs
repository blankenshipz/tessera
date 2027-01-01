import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import * as projectRules from '../project-create.mjs';
import { createAgentsView } from '../agents.mjs';
import { createCampaignsView } from '../campaigns.mjs';
import { createHealthView } from '../health.mjs';
import { createInboxPanel } from '../inbox.mjs';
import { createProjectGlance } from '../project-glance.mjs';
import { createTradingView } from '../trading.mjs';
import { createMcpApprovalsView, createMcpConnectorsView } from '../mcp-connectors.mjs';
import { planTermLines, reviseExecutionSpec, visibleText } from '../plan-terms.mjs';

// Runs the real renderer script with a minimal DOM and only the reads a plan card needs.
class Element {
  constructor(tagName = '') { Object.assign(this, { tagName, children: [], listeners: {}, dataset: {}, fields: {}, hidden: false, disabled: false, textContent: '', value: '', isConnected: true }); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  contains(node) { return this === node || this.children.some(child => child.contains?.(node)); }
  focus() {}
  replaceChildren(...nodes) { this.children = nodes; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { (this.attributes ??= {})[name] = value; }
  removeAttribute(name) { delete this.attributes?.[name]; }
  querySelector() { return this.submit ??= new Element(); }
  reset() { this.fields = {}; }
  close() {}
  showModal() {}
}
const flush = async () => { for (let i = 0; i < 8; i++) await new Promise(resolve => setImmediate(resolve)); };
const all = (node, found = []) => { found.push(node); for (const child of node.children) all(child, found); return found; };
const digest = 'd'.repeat(64);
const base = { argv: ['python', '-V'], input_snapshot_digest: 'b'.repeat(64), pinned_skill_digests: [],
  output_paths: ['out.json'], profile: 'local-cpu', docker: null, network_enabled: false, max_output_bytes: 4096 };
const egress = { profile: 'allowlist-proxy-v1', destinations: [{ host: 'data.example.com', port: 443 }, { host: 'mirror.example.org', port: 8443 }], max_egress_bytes: 1000 };
const publicFetch = { hosts: ['files.example.com'], files: [{ input: 'data', name: 'a.csv', url: 'https://files.example.com/a.csv', sha256: 'e'.repeat(64), max_bytes: 77 }], max_bytes_total: 77, cache: true };

async function render(overrides, status = 'draft', planFields = {}) {
  const nodes = new Map(); const approvals = []; const revisions = [];
  const get = id => { if (!nodes.has(id)) nodes.set(id, Object.assign(new Element(), { id })); return nodes.get(id); };
  const execution_spec = overrides === null || typeof overrides !== 'object' ? overrides : { ...base, ...overrides };
  const task = { id: 'task-1', status, revision: status === 'approved' ? 4 : 3, plan_digest: digest };
  const plan = { task_id: 'task-1', project_id: 'p1', revision: 3, plan_digest: digest, title: 'Plan', purpose: 'Purpose',
    budget_cents: 120, max_duration_seconds: 300, execution_spec, ...planFields };
  const replies = {
    status: async () => ({ id: 'connection', name: 'Fixture', endpoint: 'http://127.0.0.1:8765', organizationId: 'org', health: 'online' }),
    commandId: async () => 'command', tasks: async () => ({ tasks: [task] }), taskPlan: async () => plan,
    approve: async (...args) => { approvals.push(args[2]); return {}; },
    reviseTaskPlan: async (...args) => { revisions.push(args[2]); return {}; },
  };
  // Unrelated panels get an empty reply and may report themselves unavailable.
  const api = new Proxy(replies, { get: (target, name) => target[name] ?? (async () => ({
    workers: [], events: [], threads: [], messages: [], artifacts: [], decisions: [], experiments: [], remote_workflows: [], studies: [], turns: [], proposals: [], conversation: null })) });
  const context = vm.createContext({ ...projectRules, createCampaignsView, createAgentsView, createHealthView, createInboxPanel, createProjectGlance, createTradingView, createMcpApprovalsView, createMcpConnectorsView, createLastProject: () => ({ read: () => null, remember() {} }), planTermLines, reviseExecutionSpec, visibleText, window: { tessera: api }, TextDecoder, Uint8Array,
    document: { activeElement: null, getElementById: get, createElement: tag => new Element(tag),
      querySelector: selector => get(selector), querySelectorAll: selector => selector.includes('#tasks button') ? all(get('tasks')).filter(node => node.tagName === 'button') : [] },
    FormData: class { constructor(form) { this.fields = { ...form.fields }; } get(name) { return this.fields[name]; } } });
  vm.runInContext(readFileSync(new URL('../renderer.mjs', import.meta.url), 'utf8').replace(/^import .*;\n/gm, '') +
    "\napplyRecoveryStatus({ state: 'active', recovery_hold: false }); globalThis.hooks = { selectProject, applyConnectionHealth };", context);
  await flush();
  await context.hooks.selectProject({ id: 'p1', name: 'p1' }).catch(() => {}); await flush();
  const card = get('tasks').children[0]; const elements = all(card);
  const line = label => elements.find(node => node.textContent.startsWith(`${label}: `))?.textContent.slice(label.length + 2);
  const button = elements.find(node => ['Approve this plan', 'Plan approved'].includes(node.textContent));
  const form = get('task-revise-form');
  const revise = async edits => {
    elements.find(node => node.textContent === 'Revise this proposal').listeners.click(); await flush();
    const note = get('task-revise-carried'); const shown = note.hidden ? null : note.textContent;
    Object.assign(form.fields, edits); form.listeners.submit({ target: form, preventDefault() {} }); await flush();
    return shown;
  };
  const tick = async health => context.hooks.applyConnectionHealth({ ...await replies.status(), health });
  return { elements, line, button, approvals, revisions, revise, tick, execution_spec, notice: () => get('notice').textContent,
    warning: elements.find(node => node.attributes?.role === 'alert')?.textContent };
}

test('an egress plan shows the allowed line and can be approved', async () => {
  const view = await render({ egress });
  assert.equal(view.line('Network'), 'OUTBOUND ALLOWED via allow-list proxy to data.example.com:443, mirror.example.org:8443 (at most 1000 bytes)');
  assert.equal(view.warning, undefined); assert.equal(view.button.disabled, false);
  assert.ok(view.elements.some(node => node.textContent === 'Approving a plan does not run an experiment, issue a grant or spend funds.'));
  view.button.listeners.click(); await flush();
  assert.equal(JSON.stringify(view.approvals), JSON.stringify([{ expected_revision: 3, expected_plan_digest: digest }]));
});

test('a public fetch plan lists its files as text', async () => {
  const view = await render({ public_fetch: publicFetch });
  assert.match(view.line('Network'), /^PUBLIC DOWNLOAD ALLOWED of 1 files/);
  assert.match(view.line('Public file'), /https:\/\/files\.example\.com\/a\.csv/);
});

test('unknown and malformed terms keep the card but block approval, also after health ticks', async () => {
  for (const [overrides, term] of [[{ gpu_access: null }, 'gpu_access'], [{ egress: { ...egress, bypass: true } }, 'egress.bypass'],
    [{ network_enabled: true }, 'network_enabled'], [{ argv: 'python' }, 'argv']]) {
    const view = await render(overrides);
    assert.ok(view.warning.includes(`(${term})`), view.warning);
    assert.equal(view.line('Input snapshot'), base.input_snapshot_digest);
    assert.equal(view.button.disabled, true);
    for (const health of ['online', 'offline', 'online']) { await view.tick(health); assert.equal(view.button.disabled, true); }
    assert.equal(view.elements.find(node => node.textContent === 'Revise this proposal').disabled, false);
    view.button.listeners.click(); await flush();
    assert.equal(view.approvals.length, 0, 'an invoked approve action must refuse');
    assert.equal(view.notice(), view.warning); assert.equal(view.button.disabled, true);
  }
});

test('a title revision carries unedited terms over unchanged and says so', async () => {
  const view = await render({ egress, max_scratch_bytes: 2097152 });
  assert.equal(await view.revise({ title: 'New title' }), 'These terms are carried over unchanged: egress, max_scratch_bytes.');
  assert.equal(view.revisions.length, 1); assert.equal(view.revisions[0].title, 'New title');
  assert.deepEqual(JSON.parse(JSON.stringify(view.revisions[0].execution_spec)), view.execution_spec);
  assert.equal(await (await render({})).revise({}), null, 'nothing to carry over');
});

test('a revision this form cannot express is refused locally and names the control-plane API', async () => {
  const changed = await render({ egress });
  await changed.revise({ profile: 'kubernetes-opencode' });
  assert.equal(changed.revisions.length, 0); assert.match(changed.notice(), /egress.*PUT \/tasks\/\{id\}\/plan/);
  for (const overrides of [{ profile: 'ordinary-docker' }, { gpu_access: 1 }]) {
    const view = await render(overrides);
    assert.match(await view.revise({ title: 'New title' }), /PUT \/tasks\/\{id\}\/plan/);
    assert.equal(view.revisions.length, 0); assert.match(view.notice(), /PUT \/tasks\/\{id\}\/plan/);
  }
});

test('control and bidi characters in plan values cannot draw a line on the card', async () => {
  const fake = 'Network: none (no egress, no public download, no image build)';
  const view = await render({ argv: ['x\n' + fake, '\u202Eabc'], egress }, 'draft', { title: 'T\u2028x', purpose: `P\n${fake}` });
  assert.equal(view.line('Command / package identity'), `x\\n${fake} \\u202Eabc`);
  assert.match(view.line('Network'), /^OUTBOUND ALLOWED/);
  assert.ok(view.elements.some(node => node.textContent === `P\\n${fake}`));
  assert.ok(view.elements.some(node => node.textContent === 'T\\u2028x'));
  for (const node of view.elements) assert.doesNotMatch(node.textContent, /[\n\u2028\u202e]/);
  const unknown = await render({ ['gpu\n' + fake]: 1 });
  assert.ok(unknown.warning.includes(`gpu\\n${fake}`));
  const note = await unknown.revise({});
  assert.match(note, /PUT \/tasks\/\{id\}\/plan/); assert.doesNotMatch(note, /\n/);
});

test('a malformed specification shows a blocked card; an undefined one is unverified', async () => {
  for (const spec of ['python -V', 7, false]) {
    const view = await render(spec);
    assert.ok(view.warning.includes('(execution_spec)'), view.warning);
    assert.equal(view.button.disabled, true);
    view.button.listeners.click(); await flush(); assert.equal(view.approvals.length, 0);
    assert.match(await view.revise({ title: 'New title' }), /PUT \/tasks\/\{id\}\/plan/); assert.equal(view.revisions.length, 0);
  }
  assert.equal((await render(null)).button.disabled, false);
  assert.equal((await render(undefined, 'draft', { execution_spec: undefined })).button, undefined);
});

test('a missing required field blocks approval on the card', async () => {
  const view = await render({ profile: undefined });
  assert.ok(view.warning.includes('(profile)')); assert.equal(view.button.disabled, true);
});
