// Synthetic DOM and workspace tools for the campaigns, agents and health view modules.
import { readFileSync } from 'node:fs';

class Node {
  constructor(tagName = '') { Object.assign(this, { tagName, children: [], listeners: {}, dataset: {}, attributes: {}, hidden: false, disabled: false, value: '', checked: false, textContent: '' }); }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.textContent = ''; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  setAttribute(name, value) { this.attributes[name] = value; }
  focus() { this.wasFocused = true; }
  reset() { this.wasReset = true; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  set innerHTML(_value) { throw new Error('innerHTML must not be used'); }
}
export const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(resolve => setImmediate(resolve)); };
export const allText = node => [node.textContent, ...node.children.map(allText)].join(' ');
export const all = (node, match) => [...(match(node) ? [node] : []), ...node.children.flatMap(child => all(child, match))];
export const buttonIn = (node, label) => all(node, item => item.tagName === 'button' && item.textContent === label)[0];

/** `realKeys`: one key per command and body, as the workspace keeps it until an answer arrives. */
export function viewFixture(create, api, identity = { role: 'human', kind: 'local_owner', principalId: 'owner' }, { realKeys = false } = {}) {
  const known = new Set([...readFileSync(new URL('../index.html', import.meta.url), 'utf8').matchAll(/\bid="([^"]+)"/g)].map(match => match[1]));
  const nodes = new Map();
  const $ = id => {
    if (!known.has(id)) throw new Error(`index.html has no #${id}`);
    if (!nodes.has(id)) nodes.set(id, new Node()); return nodes.get(id);
  };
  const element = (tag, text, className) => { const node = new Node(tag); if (text !== undefined) node.textContent = text; if (className) node.className = className; return node; };
  const state = { epoch: 1, connectionId: 'one', project: { id: 'p1' }, mutable: true, errors: [], notices: [], commands: [] };
  const calls = [];
  const recorded = new Proxy({}, { get: (_target, name) => async (...args) => {
    calls.push([name, ...args]);
    if (!Object.hasOwn(api, name)) throw new Error(`unexpected ${name}`);
    return api[name](...args);
  } });
  const scope = () => ({ epoch: state.epoch, connectionId: state.connectionId, project: state.project });
  const current = started => started.epoch === state.epoch && started.connectionId === state.connectionId && started.project === state.project;
  const view = create({ api: recorded, $, element, scope, current, identity: () => identity, canMutate: () => state.mutable,
    recordFields: rows => { const list = element('dl'); for (const [name, value] of rows) list.append(element('dt', name), element('dd', String(value))); return list; },
    disclosure: (label, ...content) => { const node = element('details'); node.append(element('summary', label), ...content); return node; },
    notice: text => state.notices.push(text),
    guarded: async work => { try { await work(); } catch (error) { state.errors.push(error.message); } },
    command: async (name, body, execute, valid) => { if (!valid()) throw new Error('changed'); state.commands.push([name, body]); return execute(state.connectionId, realKeys ? JSON.stringify([name, body]) : 'key'); } });
  return { view, $, calls, state, named: name => calls.filter(call => call[0] === name),
    click: async button => { button.listeners.click(); await settle(); },
    submit: async id => { $(id).listeners.submit({ preventDefault() {} }); await settle(); } };
}
