import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import vm from 'node:vm';
import { MODULES_UNREADABLE, NO_MODULES, NOT_ENABLED, moduleChoices, projectBody } from '../project-create.mjs';

const read = name => readFileSync(new URL(`../${name}`, import.meta.url), 'utf8');
const html = read('index.html'); const source = read('renderer.mjs');
const start = html.indexOf('<dialog id="project-dialog"');
const dialog = html.slice(start, html.indexOf('</dialog>', start));
const reply = { modules: [
  { module_id: 'tessera.trading', installed: true, enabled: true, active: true },
  { module_id: 'tessera.robotics', installed: true, enabled: false, active: false },
  { module_id: 'tessera.worldsim', installed: false, enabled: true, active: false },
] };

class Node {
  constructor() { this.children = []; this.listeners = {}; this.fields = {}; this.attributes = {}; this.isConnected = true; this.resets = 0; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  querySelector() { return this.button ??= new Node(); }
  reset() { this.fields = {}; this.resets++; }
  showModal() { this.open = true; }
  close() { this.open = false; }
}
// Run the renderer's own dialog code, from the opener to the end of the submit handler.
function fixture(api) {
  const nodes = new Map(); const get = id => { if (!nodes.has(id)) nodes.set(id, new Node()); return nodes.get(id); };
  const calls = []; const errors = [];
  const cut = (from, to) => { const at = source.indexOf(from); const end = source.indexOf(to, at); assert.ok(at >= 0 && end > at, from); return source.slice(at, end); };
  const context = vm.createContext({ $: get, MODULES_UNREADABLE, NO_MODULES, moduleChoices, projectBody, epoch: 1, connectionId: 'c1', serverModulesAsked: 0, updatePhysicalAiServer() {}, canMutate: () => true,
    api: { createProject: async (id, body, key) => { calls.push({ id, body, key }); return { id: 'p1' }; }, ...api },
    element: (_tag, text, className) => Object.assign(new Node(), { textContent: text ?? '', className }),
    guarded: async work => { try { await work(); } catch (error) { errors.push(error.message); } },
    command: async (_scope, _body, execute) => execute('c1', 'key'), loadProjects: async () => {}, selectProject: async () => {},
    FormData: class { constructor(form) { this.fields = form.fields; } get(name) { return this.fields[name] ?? null; } } });
  vm.runInContext(cut('async function moduleList(read)', '\n}\n') + '\n}\n' + cut('async function readServerModules(id)', '\n}\n') + '\n}\n' + cut('function openCreationDialog(kind)', "$('task-new').addEventListener") + cut("$('project-form').addEventListener('submit'", "$('task-form').addEventListener"), context);
  return { get, calls, errors, context,
    open: async () => { get('project-new').listeners.click(); await flush(); },
    submit: async fields => { const form = get('project-form'); form.fields = fields; form.listeners.submit({ target: form, preventDefault() {} }); await flush(); },
    rows: () => get('project-modules-list').children.map(row => ({ input: row.children[0].children[0], label: row.children[0].children[1].textContent, help: row.children[1] })) };
}
const flush = () => new Promise(resolve => setImmediate(resolve));
const plain = value => JSON.parse(JSON.stringify(value));

test('the dialog labels its groups and defaults to hands-on', () => {
  assert.match(dialog, /<fieldset id="project-modules"[^>]*><legend>Domain modules<\/legend>/);
  assert.match(dialog, /Leave all unchecked for a general research project\. You can change this later in the project\./);
  assert.match(dialog, /<label>Involvement level<select name="involvement_level"/);
  assert.deepEqual([...dialog.matchAll(/<option value="([^"]+)"( selected)?/g)].map(match => [match[1], Boolean(match[2])]),
    [['hands_on', true], ['escalation', false], ['autonomous', false]]);
});

test('installed modules are off by default; those not enabled are labelled and disabled', async () => {
  const ui = fixture({ listModules: async () => reply }); await ui.open();
  const rows = ui.rows();
  assert.deepEqual(rows.map(row => [row.label, row.input.checked, row.input.disabled]),
    [['Trading', false, false], [`Robotics (${NOT_ENABLED})`, false, true]]);
  for (const row of rows) assert.equal(row.input.attributes['aria-describedby'], row.help.id);
  assert.match(rows[0].help.textContent, /No orders are placed\./);
  assert.equal(ui.get('project-modules-note').hidden, true);
});

test('the request carries the selected modules and level, and reopening starts clean', async () => {
  const ui = fixture({ listModules: async () => reply }); await ui.open();
  for (const row of ui.rows()) row.input.checked = true;
  await ui.submit({ name: 'Signals', involvement_level: 'escalation' });
  assert.deepEqual(plain(ui.calls), [{ id: 'c1', key: 'key', body: { name: 'Signals', modules: ['tessera.trading'], involvement_level: 'escalation' } }]);
  assert.equal(ui.get('project-dialog').open, false);
  assert.deepEqual(ui.get('project-form').fields, {});
  await ui.open();
  assert.ok(ui.rows().every(row => row.input.checked === false));
});

test('an unreadable or empty module list still allows creation', async () => {
  for (const [listModules, note] of [[async () => { throw new Error('offline'); }, MODULES_UNREADABLE], [async () => null, MODULES_UNREADABLE], [async () => ({ modules: [] }), NO_MODULES]]) {
    const ui = fixture({ listModules }); await ui.open();
    assert.equal(ui.get('project-modules-note').textContent, note);
    assert.equal(ui.get('project-modules-note').hidden, false);
    assert.deepEqual(ui.rows(), []);
    await ui.submit({ name: 'General' });
    assert.deepEqual(plain(ui.calls[0].body), { name: 'General', modules: [], involvement_level: 'hands_on' });
  }
});

test('a module list from an earlier connection is dropped', async () => {
  let answer; const ui = fixture({ listModules: () => new Promise(resolve => { answer = resolve; }) });
  await ui.open(); ui.context.epoch = 2; answer(reply); await flush();
  assert.deepEqual(ui.rows(), []);
});

test('a refusal reaches the error display and keeps the draft', async () => {
  const ui = fixture({ listModules: async () => reply, createProject: async () => { throw new Error('Control request failed (400).'); } });
  await ui.open(); ui.rows()[0].input.checked = true;
  await ui.submit({ name: 'Refused' });
  assert.deepEqual(ui.errors, ['Control request failed (400).']);
  assert.equal(ui.get('project-dialog').open, true);
  assert.equal(ui.rows()[0].input.checked, true);
  assert.equal(ui.get('project-form').button.disabled, false);
});

test('Desktop and Remote Web both serve the dialog rules', () => {
  assert.match(read('main.mjs'), /\['\/project-create\.mjs', 'project-create\.mjs'\]/);
  assert.match(read('../src/tessera_control/web_server.py'), /"project-create\.mjs"/);
});
