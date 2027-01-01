import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { connectionPhase, installShell, labelTable, showInstallFailure } from '../web-shell.mjs';
import { createInboxPanel } from '../../desktop/inbox.mjs';
import { all, buttonIn, settle as settleView, viewFixture } from '../../desktop/test/view-fixture.mjs';

const html = readFileSync(new URL('../../desktop/index.html', import.meta.url), 'utf8');
const knownIds = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]));

class Node {
  constructor(tagName) { Object.assign(this, { tagName, children: [], listeners: {}, dataset: {}, attributes: {}, hidden: false, textContent: '', siblings: [] }); }
  append(...nodes) { this.children.push(...nodes); }
  prepend(node) { node.remove(); node.parentNode = this; this.children.unshift(node); this.prepends = (this.prepends ?? 0) + 1; }
  remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(child => child !== this); this.parentNode = null; }
  contains(node) { return this === node || this.children.some(child => child.contains(node)); }
  before(...nodes) { this.siblings.push(...nodes); }
  after(...nodes) { this.siblings.push(...nodes); }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  getClientRects() { return this.unrendered ? [] : [{}]; }
  addEventListener(name, handler) { this.listeners[name] = handler; }
  dispatchEvent(event) { this.dispatched = [...(this.dispatched ?? []), event]; }
  focus() { Node.focused = this; }
  click() { this.clicks = (this.clicks ?? 0) + 1; this.listeners.click?.(); }
  matches() { return this.className === 'data-table'; }
  querySelectorAll(selector) {
    const wanted = selector.split(' ');
    if (selector === 'textarea, input, select') return this.fields ?? [];
    if (selector.startsWith('button, a, ')) return this.children.filter(child => child.tagName === 'button');
    const found = [];
    const visit = (node, inBody) => {
      for (const child of node.children) {
        const tag = child.tagName;
        const hit = wanted.length === 2 ? inBody && tag === wanted[1]
          : selector === 'table.data-table' ? child.className === 'data-table' : tag === selector;
        if (hit) found.push(child);
        visit(child, inBody || tag === 'tbody');
      }
    };
    visit(this, false);
    return found;
  }
}

const noTimers = { setTimeout: () => 0, clearTimeout() {} };
function shell({ api = {}, link = {}, timers = noTimers, now, formatTime, onLine = true } = {}) {
  const nodes = new Map(); const observers = [];
  const listeners = {}; const media = {}; const windowListeners = {};
  const state = { reloads: 0, dialogOpen: false, dialog: new Node('dialog') };
  const document = {
    documentElement: new Node('html'), body: new Node('body'),
    getElementById(id) {
      if (!knownIds.has(id)) throw new Error(`desktop/index.html has no #${id}`);
      if (!nodes.has(id)) nodes.set(id, new Node('node'));
      return nodes.get(id);
    },
    createElement: tag => new Node(tag),
    querySelector(selector) {
      if (selector === 'aside') { if (!nodes.has('aside')) nodes.set('aside', new Node('aside')); return nodes.get('aside'); }
      assert.equal(selector, 'dialog[open]');
      return state.dialogOpen ? state.dialog : null;
    },
    querySelectorAll(selector) {
      assert.equal(selector, 'dialog[open]');
      return state.dialogOpen ? [state.dialog] : [];
    },
    addEventListener(name, handler) { listeners[name] = handler; },
    get activeElement() { return Node.focused; },
  };
  const $ = id => document.getElementById(id);
  $('connection-status').textContent = 'Not connected';
  $('project-title').textContent = 'Start with a question.';
  $('workspace-view-title').textContent = 'RESEARCH WORKSPACE';
  class MutationObserver {
    constructor(callback) { this.callback = callback; }
    observe(node, options) { observers.push({ node, options, callback: this.callback }); }
  }
  class Event { constructor(type, options) { Object.assign(this, { type }, options); } }
  $('admin-workspace').hidden = true;
  installShell({ document, api, link, timers, now, formatTime, MutationObserver, Event,
    window: { addEventListener(name, handler) { windowListeners[name] = handler; },
      location: { reload() { state.reloads++; } }, navigator: { onLine } },
    matchMedia: query => ({ addEventListener: (_name, handler) => { media.query = query; media.change = handler; } }) });
  const aside = nodes.get('aside');
  const [topbar, scrim] = aside.siblings;
  const [menu, title, inbox, badge] = topbar.children;
  return { $, aside, topbar, scrim, menu, title, inbox, badge, listeners, windowListeners, media, state, document, root: document.documentElement,
    main: $('main-content'), panel: $('notice').siblings[0], banner: $('notice').siblings[1], retry: $('notice').siblings[2],
    network: $('notice').siblings[3], stale: $('notice').siblings[4], failure: $('notice').siblings[5],
    mutate(node, text) { if (text !== undefined) node.textContent = text;
      for (const item of observers) if (item.node === node) item.callback([]); },
    added(node) { observers.find(item => item.node === document.body).callback([{ addedNodes: [node] }]); } };
}

test('the drawer opens and closes with aria-expanded, inert and focus', () => {
  const { menu, main, root, aside, scrim, topbar } = shell();
  assert.equal(topbar.id, 'web-topbar');
  assert.equal(menu.attributes['aria-controls'], aside.id);
  assert.equal(menu.attributes['aria-expanded'], 'false');
  assert.equal(main.inert, false);
  menu.listeners.click();
  assert.equal(root.dataset.drawer, 'open');
  assert.equal(menu.attributes['aria-expanded'], 'true');
  assert.equal(main.inert, true);
  assert.equal(Node.focused, aside);
  scrim.listeners.click();
  assert.equal(root.dataset.drawer, 'closed');
  assert.equal(menu.attributes['aria-expanded'], 'false');
  assert.equal(main.inert, false);
  assert.equal(Node.focused, menu);
});

test('choosing a view closes the drawer; other sidebar clicks do not', () => {
  const { menu, aside, root } = shell();
  menu.listeners.click();
  let selector;
  aside.listeners.click({ target: { closest: value => { selector = value; return null; } } });
  assert.equal(root.dataset.drawer, 'open');
  for (const part of ['#projects button', '#workspace-navigation button', '#server-navigation button', '.sidebar-tools button']) assert.ok(selector.includes(part));
  aside.listeners.click({ target: { closest: () => ({}) } });
  assert.equal(root.dataset.drawer, 'closed');
});

test('Escape closes the drawer unless a dialog owns it', () => {
  const { menu, listeners, root, state } = shell();
  menu.listeners.click();
  listeners.keydown({ key: 'a' });
  state.dialogOpen = true; listeners.keydown({ key: 'Escape' });
  assert.equal(root.dataset.drawer, 'open');
  state.dialogOpen = false; listeners.keydown({ key: 'Escape' });
  assert.equal(root.dataset.drawer, 'closed');
});

test('widening past the breakpoint never leaves the workspace inert', () => {
  const { menu, main, media } = shell();
  menu.listeners.click();
  assert.equal(media.query, '(max-width: 900px), (max-width: 1000px) and (max-height: 500px)');
  media.change({ matches: true });
  assert.equal(main.inert, true);
  media.change({ matches: false });
  assert.equal(main.inert, false);
});

test('the top bar mirrors titles and connection health', () => {
  const { $, title, badge, mutate } = shell();
  assert.equal(title.children[0].textContent, 'Start with a question.');
  mutate($('project-title'), 'Pilot'); mutate($('workspace-view-title'), 'EXPERIMENTS');
  assert.deepEqual(title.children.map(node => node.textContent), ['Pilot', 'EXPERIMENTS']);
  mutate($('connection-status'), 'name\nhttps://web.test\norg\nonline');
  assert.equal(badge.dataset.health, 'online');
  mutate($('connection-status'), 'name\nhttps://web.test\norg\noffline — displayed data may be stale');
  assert.equal(badge.dataset.health, 'offline');
  assert.equal(connectionPhase('Not connected'), 'disconnected');
});

test('the top bar shows how many items wait and opens the inbox', () => {
  const { $, inbox, main, menu, root, mutate } = shell();
  const count = inbox.children[1];
  assert.equal(inbox.hidden, true, 'hidden until signed in');
  mutate($('connection-status'), 'name\nhttps://web.test\norg\nonline');
  assert.equal(inbox.hidden, false); assert.equal(count.hidden, true); assert.equal(inbox.attributes['aria-label'], 'Inbox');
  mutate($('inbox-badge'), '3 waiting');
  assert.equal(count.hidden, false); assert.equal(count.textContent, '3'); assert.equal(inbox.attributes['aria-label'], 'Inbox, 3 waiting');
  mutate($('inbox-badge'), '3+ waiting');
  assert.equal(count.textContent, '3+'); assert.equal(inbox.attributes['aria-label'], 'Inbox, 3+ waiting');
  menu.listeners.click(); inbox.listeners.click();
  assert.equal($('view-inbox').clicks, 1); assert.equal(root.dataset.drawer, 'closed'); assert.equal(main.inert, false); assert.equal(Node.focused, main);
  mutate($('inbox-badge'), '');
  assert.equal(count.hidden, true); assert.equal(inbox.attributes['aria-label'], 'Inbox');
  mutate($('connection-status'), OFFLINE); assert.equal(inbox.hidden, false);
  inbox.focus(); mutate($('connection-status'), 'Not connected');
  assert.equal(inbox.hidden, true); assert.equal(Node.focused, main);
});

test('the shell connects by itself and offers reconnect and sign-out when disconnected', async () => {
  let signedOut = 0;
  const { $, panel, mutate, root } = shell({ api: { disconnect: async () => { signedOut++; throw new Error('not confirmed'); } } });
  const [event] = $('connection-form').dispatched;
  assert.deepEqual([event.type, event.bubbles, event.cancelable], ['submit', true, true]);
  assert.equal(root.dataset.webConnection, 'connecting');
  assert.equal(panel.hidden, true);
  assert.equal($('disconnect').textContent, 'Sign out');
  assert.equal($('connection-open').dataset.webHidden, 'true');
  assert.equal($('local-control-start').dataset.webHidden, 'true');
  mutate($('connection-status'), 'Not connected');
  assert.equal(panel.hidden, false);
  const [message, reconnect, signOut] = panel.children;
  await signOut.listeners.click();
  assert.equal(signedOut, 1);
  assert.equal(message.textContent, 'not confirmed');
  reconnect.listeners.click();
  assert.equal($('connection-form').dispatched.length, 2);
  assert.equal(panel.hidden, true);
});

test('native-only controls are explained', () => {
  const { $ } = shell();
  for (const id of ['namespace-setup', 'admin-issuance-status']) assert.match($(id).siblings[0].textContent, /^Desktop-only: /);
});

function sampleTable() {
  const make = (tag, children = [], text = '') => { const node = new Node(tag); node.append(...children); node.textContent = text; return node; };
  const cells = [make('td', [], 'nightly'), make('td', [], 'ok')];
  const table = make('table', [
    make('thead', [make('tr', [make('th', [], 'Backup'), make('th', [], 'State')])]),
    make('tbody', [make('tr', cells)]),
  ]);
  table.className = 'data-table';
  return { table, cells };
}

test('table cells carry their column heading, including tables added later', () => {
  const direct = sampleTable(); labelTable(direct.table);
  assert.deepEqual(direct.cells.map(cell => cell.dataset.label), ['Backup', 'State']);
  assert.equal(direct.table.attributes.role, 'table');
  const { added } = shell();
  const later = sampleTable(); const wrap = new Node('div'); wrap.append(later.table);
  added(wrap);
  assert.deepEqual(later.cells.map(cell => cell.dataset.label), ['Backup', 'State']);
  added({ nodeType: 3 }); // A text node is ignored.
});

test('every selector and form the shell relies on is in the desktop page', () => {
  for (const id of ['connection-form', 'connection-status', 'projects', 'workspace-navigation', 'server-navigation']) assert.ok(knownIds.has(id));
  assert.equal(html.match(/<aside\b/g).length, 1);
  assert.match(html, /class="sidebar-tools"/);
  // Dialogs outside <main> stay usable while the drawer makes <main> inert.
  assert.ok(html.indexOf('<dialog') > html.indexOf('</main>'));
});

const OFFLINE = 'name\nhttps://web.test\norg\noffline — displayed data may be stale';
const ONLINE = 'name\nhttps://web.test\norg\nonline';
const settle = () => new Promise(setImmediate);

/** A shell with a manual clock. `state` holds what the next probe reports. */
function outage(result = 'offline') {
  const clock = { time: 0, timers: new Map(), next: 1 };
  const probe = { result, count: 0, busy: false };
  const page = shell({
    link: { busy: () => probe.busy, async probe() { probe.count++; return probe.pending ?? probe.result; } },
    now: () => clock.time,
    formatTime: ms => `T+${ms}`,
    timers: {
      setTimeout(run, delay) { clock.timers.set(clock.next, { run, at: clock.time + delay }); return clock.next++; },
      clearTimeout(id) { clock.timers.delete(id); },
    },
  });
  const advance = async ms => {
    const end = clock.time + ms;
    for (;;) {
      const due = [...clock.timers].filter(([, item]) => item.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      clock.timers.delete(due[0]); clock.time = due[1].at; due[1].run(); await settle();
    }
    clock.time = end;
  };
  const phase = text => page.mutate(page.$('connection-status'), text);
  page.$('refresh').disabled = false;
  phase(ONLINE);
  return { ...page, clock, probe, advance, phase };
}

test('an offline page retries with a growing, capped delay and says so', async () => {
  const { probe, clock, advance, phase, banner, $ } = outage();
  assert.equal(banner.attributes.role, 'status');
  assert.equal(banner.textContent, '');
  await advance(60000);
  assert.equal(probe.count, 0, 'nothing runs while online');
  phase(OFFLINE);
  assert.match(banner.textContent, /Retrying automatically/);
  const at = [];
  for (let elapsed = 0; elapsed < 100; elapsed++) {
    const before = probe.count;
    if (elapsed % 3 === 0) phase(OFFLINE); // The renderer often rewrites the same status.
    assert.ok(clock.timers.size <= 1);
    await advance(1000);
    if (probe.count > before) at.push(elapsed + 1);
  }
  assert.deepEqual(at, [5, 15, 35, 65, 95]);
  assert.equal($('refresh').clicks, undefined, 'a failed check does not reload the page');
});

test('recovery refreshes once, clears the message and stops', async () => {
  const { probe, clock, advance, phase, banner, $ } = outage('online');
  phase(OFFLINE);
  await advance(5000);
  assert.equal($('refresh').clicks, 1);
  phase(ONLINE);
  assert.doesNotMatch(banner.textContent, /Retrying/);
  await advance(600000);
  assert.equal(banner.textContent, '');
  assert.equal(clock.timers.size, 0);
  assert.equal(probe.count, 1);
});

test('a connection that drops again at once keeps backing off', async () => {
  const { probe, advance, phase, $ } = outage('online');
  phase(OFFLINE); await advance(5000);
  phase(OFFLINE); // The refresh failed.
  await advance(9000); assert.equal(probe.count, 1);
  await advance(1000); assert.equal(probe.count, 2);
  assert.equal($('refresh').clicks, 2);
  phase(ONLINE); await advance(60000);
  phase(OFFLINE); await advance(5000);
  assert.equal(probe.count, 3, 'a stable connection starts over');
});

test('a hidden page does not retry; showing it or regaining the network checks at once', async () => {
  const { probe, clock, advance, phase, document, listeners, windowListeners } = outage();
  phase(OFFLINE);
  document.hidden = true; listeners.visibilitychange();
  assert.equal(clock.timers.size, 0);
  windowListeners.online();
  phase(OFFLINE);
  await advance(600000);
  assert.equal(probe.count, 0);
  document.hidden = false; listeners.visibilitychange(); await settle();
  assert.equal(probe.count, 1);
  windowListeners.online(); await settle();
  assert.equal(probe.count, 2);
  phase(ONLINE);
  windowListeners.online(); listeners.visibilitychange(); await settle();
  assert.equal(probe.count, 2, 'an online page has nothing to check');
});

test('checks never overlap and wait for the page\'s own requests', async () => {
  const { probe, advance, phase, windowListeners, $ } = outage('online');
  probe.busy = true;
  phase(OFFLINE); await advance(20000); windowListeners.online(); await settle();
  assert.equal(probe.count, 0);
  probe.busy = false;
  let finish; probe.pending = new Promise(resolve => { finish = resolve; });
  await advance(5000);
  windowListeners.online(); await advance(60000);
  assert.equal(probe.count, 1);
  probe.busy = true; finish('online'); await settle();
  assert.equal($('refresh').clicks, undefined, 'a command started meanwhile is left alone');
});

test('sign-out, disconnection and session expiry stop the checks', async () => {
  const signedOut = outage();
  signedOut.phase(OFFLINE); signedOut.phase('Not connected');
  assert.equal(signedOut.clock.timers.size, 0);
  assert.equal(signedOut.banner.textContent, '');
  assert.equal(signedOut.panel.hidden, false);

  const expired = outage('expired');
  expired.phase(OFFLINE); await expired.advance(600000);
  assert.equal(expired.probe.count, 1);
  assert.equal(expired.$('refresh').clicks, undefined);
  assert.equal(expired.$('connection-form').dispatched.length, 1, 'reconnecting would replace /login#expired');

  const refused = outage('disconnected');
  refused.phase(OFFLINE); await refused.advance(600000);
  assert.equal(refused.probe.count, 1);
  assert.equal(refused.$('projects-more').clicks, 1, 'the renderer learns that it is disconnected');
});

test('recovery keeps open work instead of reloading over it', async () => {
  const cases = {
    dialog: page => { page.state.dialogOpen = true; },
    draft: page => { page.main.fields = [{ type: 'textarea', value: 'My note', defaultValue: '' }]; },
    administration: page => { page.$('admin-workspace').hidden = false; },
  };
  for (const [name, open] of Object.entries(cases)) {
    const page = outage('online');
    open(page);
    page.phase(OFFLINE); await page.advance(5000); page.phase(ONLINE);
    assert.equal(page.$('refresh').clicks, undefined, name);
    assert.equal(page.$('projects-more').clicks, 1, name);
    assert.match(page.banner.textContent, /not reloaded/, name);
    page.$('refresh').click();
    assert.equal(page.banner.textContent, '', name);
  }
});

test('a changed choice or number is a draft; untouched fields and the list filter are not', async () => {
  const option = (props = {}) => ({ defaultSelected: false, disabled: false, ...props });
  const select = (selectedIndex, options, id = '') => ({ id, options, selectedIndex, value: 'x' });
  // As in a browser: without a value attribute, `value` is "on" and `defaultValue` is empty.
  const box = (checked, defaultChecked, props = {}) => ({ type: 'checkbox', value: 'on', defaultValue: '', checked, defaultChecked, ...props });
  const cases = [
    ['changed choice', select(1, [option(), option()]), true],
    ['changed from a marked default', select(0, [option(), option({ defaultSelected: true })]), true],
    ['changed number', { type: 'number', value: '2', defaultValue: '1' }, true],
    ['first choice without a marked default', select(0, [option(), option()]), false],
    ['first enabled choice', select(1, [option({ disabled: true }), option()]), false],
    ['marked default', select(1, [option(), option({ defaultSelected: true })]), false],
    ['empty list', select(-1, []), false],
    ['untouched number', { type: 'number', value: '1', defaultValue: '1' }, false],
    ['delegation filter', select(1, [option(), option()], 'delegation-status'), false],
    ['Trading scenario', select(1, [option(), option()], 'trading-scenario'), false],
    ['inbox filter', select(1, [option(), option()], 'inbox-scope'), false],
    ['inbox snoozed filter', box(true, false, { id: 'inbox-snoozed' }), false],
    ['untouched checkbox', box(false, false), false],
    ['checkbox left checked', box(true, true), false],
    ['checked confirmation', box(true, false), true],
    ['cleared checkbox', box(false, true), true],
    ['untouched radio', box(false, false, { type: 'radio' }), false],
    ['chosen radio', box(true, false, { type: 'radio' }), true],
    ['Trading proposal filter', select(1, [option(), option()], 'trading-proposal-kind'), false],
  ];
  for (const [name, field, kept] of cases) {
    const page = outage('online');
    page.main.fields = [field];
    page.phase(OFFLINE); await page.advance(5000);
    assert.equal(page.$(kept ? 'projects-more' : 'refresh').clicks, 1, name);
    assert.equal(page.$(kept ? 'refresh' : 'projects-more').clicks, undefined, name);
  }
  const closed = outage('online');
  const leftover = Object.assign(new Node('input'), { value: '2', defaultValue: '' });
  closed.$('admin-workspace').append(leftover); closed.main.fields = [leftover];
  closed.phase(OFFLINE); await closed.advance(5000);
  assert.equal(closed.$('refresh').clicks, 1, 'fields of the closed administration page');
});

test('the mounted inbox allows the reload until it holds a real draft', async () => {
  const ok = value => ({ ok: true, value });
  const waiting = { item_id: 'campaign_approval:c1', kind: 'campaign_approval', project_id: 'p1', subject: { kind: 'campaign', id: 'c1' },
    subject_digest: 'd'.repeat(64), revision: 3, title: 'Approve campaign', reasons: [], cost_cents: 500, state: 'open', allowed_actions: ['approve'] };
  const mount = () => {
    const ui = viewFixture(createInboxPanel, {
      ownerInbox: async () => ok({ items: [waiting], next_cursor: null, counts: { total: 1, overdue: 0 }, sources_unavailable: [] }),
      involvement: async (_id, project) => ok({ project_id: project, effective_level: 'hands_on', scopes: [] }),
      setInvolvement: async () => ok({}),
    });
    const root = ui.$('inbox-root');
    const labelled = text => all(root, node => node.tagName === 'label' && node.textContent.startsWith(text))[0].children[0];
    return { ...ui, root, labelled, press: label => ui.click(buttonIn(root, label)) };
  };
  // The synthetic nodes lack what a browser derives from a field that has no HTML attributes.
  const asBrowser = node => {
    const { id = '', type, value, checked } = node;
    if (node.tagName === 'select') {
      return { id, value, selectedIndex: node.children.findIndex(option => option.value === value),
        options: node.children.map(() => ({ defaultSelected: false, disabled: false })) };
    }
    return type === 'checkbox' ? { id, type, value: 'on', defaultValue: '', checked, defaultChecked: false } : { id, type, value, defaultValue: '' };
  };
  const recovers = async (ui, kept, name) => {
    const page = outage('online');
    page.main.fields = all(ui.root, node => ['textarea', 'input', 'select'].includes(node.tagName)).map(asBrowser);
    assert.ok(page.main.fields.length >= 7, `${name}: the inbox fields are there`);
    page.phase(OFFLINE); await page.advance(5000);
    assert.equal(page.$(kept ? 'projects-more' : 'refresh').clicks, 1, name);
    assert.equal(page.$(kept ? 'refresh' : 'projects-more').clicks, undefined, name);
  };
  const type = (label, value) => async ui => { ui.labelled(label).value = value; };
  const check = label => async ui => { ui.labelled(label).checked = true; };
  const setLevel = async ui => {
    ui.labelled('New level').value = 'escalation'; ui.labelled('Reason').value = 'trusted'; ui.labelled('I understand').checked = true;
    await ui.press('Set this level');
    assert.equal(ui.named('setInvolvement').length, 1);
  };
  await recovers(mount(), false, 'never opened');
  const cases = [
    ['opened and loaded', async () => {}, false],
    ['no project, so every project is listed', async ui => {
      ui.view.clear(); ui.state.project = null; await ui.view.load();
      assert.equal(ui.labelled('Show').value, 'all');
    }, false],
    ['filters', async ui => {
      ui.labelled('Show').value = 'all'; ui.labelled('Include snoozed').checked = true;
      ui.labelled('Level of').value = 'agent'; ui.labelled('Campaign ID').value = 'chem';
    }, false],
    ['a chosen item filter', async ui => {
      const before = ui.calls.length; await ui.press('New / unseen');
      assert.equal(buttonIn(ui.root, 'New / unseen').attributes['aria-pressed'], 'true'); assert.equal(ui.calls.length, before);
    }, false],
    ['a typed message under a filter that leaves its item out', async ui => {
      await ui.press('Approve'); ui.labelled('Message').value = 'Looks right'; await ui.press('Snoozed');
    }, true],
    ['an open decision with nothing entered', ui => ui.press('Approve'), false],
    ['a level that was set', setLevel, false],
    ['a level choice discarded with its project', async ui => { await type('New level', 'escalation')(ui); ui.view.clear(); }, false],
    ['typed message', async ui => { await ui.press('Approve'); await type('Message', 'Looks right')(ui); }, true],
    ['confirmed decision', async ui => { await ui.press('Approve'); await check('I reviewed')(ui); }, true],
    ['chosen level', type('New level', 'escalation'), true],
    ['typed reason', type('Reason', 'trusted'), true],
    ['confirmed level', check('I understand'), true],
  ];
  for (const [name, act, kept] of cases) {
    const ui = mount(); await ui.view.load(); await act(ui); await settleView();
    assert.deepEqual(ui.state.errors, [], name);
    await recovers(ui, kept, name);
  }
});

const UNKNOWN = 'Command outcome is unknown. Reconnect to this connection.';

test('the warning about an interrupted command survives recovery', async () => {
  const page = outage('online');
  page.phase(OFFLINE); page.mutate(page.$('notice'), UNKNOWN);
  await page.advance(5000);
  assert.equal(page.$('refresh').clicks, 1);
  page.mutate(page.$('notice'), ''); page.phase(ONLINE);
  assert.match(page.banner.textContent, /may have been recorded/);
  page.$('refresh').click();
  assert.equal(page.banner.textContent, '');
});

test('an interrupted command in an open dialog recovers at once and keeps its warning', async () => {
  for (const resubmitted of [false, true]) {
    const page = outage('online');
    const { dialog } = page.state;
    page.state.dialogOpen = true;
    page.phase(OFFLINE); page.mutate(page.$('notice'), UNKNOWN);
    if (resubmitted) page.mutate(page.$('notice'), 'Control plane is offline; displayed context may be stale.');
    await page.advance(5000);
    assert.equal(page.$('projects-more').clicks, 1);
    assert.equal(page.$('refresh').clicks, undefined);
    page.mutate(page.$('notice'), ''); page.phase(ONLINE);
    assert.match(page.banner.textContent, /may have been recorded.*not reloaded/);
    assert.equal(page.clock.timers.size, 1, 'only the end of "Back online." is pending');
    // The banner is behind the dialog.
    assert.match(dialog.children[0].textContent, /may have been recorded/);
    assert.equal(dialog.children[0].attributes.role, 'alert');
    page.phase(OFFLINE); await page.advance(10000); page.phase(ONLINE);
    assert.equal(dialog.prepends, 1, 'a second outage does not announce it again');
    dialog.listeners.close();
    assert.equal(dialog.children.length, 0);
  }
});

test('a Refresh that fails while offline does not lose the warning', async () => {
  const page = outage();
  page.phase(OFFLINE); page.mutate(page.$('notice'), UNKNOWN);
  page.$('refresh').click();
  page.mutate(page.$('notice'), 'Control plane unavailable.'); page.phase(OFFLINE);
  page.phase(ONLINE);
  assert.match(page.banner.textContent, /may have been recorded/);
});

test('recovery is announced once, briefly, and only after an outage', async () => {
  const page = outage('online');
  const { banner, phase, advance, clock } = page;
  assert.equal(banner.textContent, '', 'the first connection is not a recovery');
  const texts = []; let text = banner.textContent;
  Object.defineProperty(banner, 'textContent', { get: () => text, set(value) { text = value; texts.push(value); } });
  phase(OFFLINE); await advance(5000);
  phase(ONLINE); phase(ONLINE); await advance(3000); phase(ONLINE);
  assert.equal(text, 'Back online.');
  await advance(5000); phase(ONLINE);
  assert.deepEqual(texts.slice(1), ['Back online.', '']);
  phase(OFFLINE); phase(ONLINE); phase(OFFLINE);
  assert.match(text, /Retrying/);
  assert.equal(clock.timers.size, 1, 'the message timer ended with the connection');
  phase(ONLINE); page.$('refresh').click();
  assert.equal(text, '');
  assert.equal(clock.timers.size, 0);
});

test('an outage while connecting is finished by connecting again', async () => {
  const page = outage('online');
  page.$('refresh').disabled = true;
  page.phase(OFFLINE); await page.advance(5000);
  assert.equal(page.$('connection-form').dispatched.length, 2);
  assert.equal(page.$('refresh').clicks, undefined);
});

test('Retry now checks at once, says so, and leaves automatic checks running', async () => {
  const { probe, advance, phase, banner, retry, $ } = outage();
  assert.equal(retry.textContent, 'Retry now');
  assert.equal(retry.attributes['aria-describedby'], banner.id);
  assert.equal(retry.hidden, true, 'nothing to retry while online');
  phase(OFFLINE);
  assert.equal(retry.hidden, false);
  await advance(6000); assert.equal(probe.count, 1);
  let answer; probe.pending = new Promise(resolve => { answer = resolve; });
  const pressed = retry.listeners.click();
  assert.equal(probe.count, 2, 'no waiting for the timer');
  assert.equal(banner.textContent, 'Checking the control plane now…');
  assert.equal(retry.attributes['aria-disabled'], 'true');
  phase(OFFLINE); // The renderer rewriting its status does not end the check.
  assert.match(banner.textContent, /^Checking/);
  retry.listeners.click();
  assert.equal(probe.count, 2, 'a second press does not start a second check');
  answer('offline'); await pressed;
  assert.match(banner.textContent, /Retrying automatically/);
  assert.equal(retry.attributes['aria-disabled'], 'false');
  probe.pending = undefined;
  await advance(10000); assert.equal(probe.count, 3, 'automatic checks continue, from the short delay');
  probe.result = 'online'; await retry.listeners.click();
  assert.equal($('refresh').clicks, 1);
});

test('Retry now joins an automatic check that is already running', async () => {
  const { probe, advance, phase, banner, retry } = outage();
  let answer; probe.pending = new Promise(resolve => { answer = resolve; });
  phase(OFFLINE); await advance(5000);
  const pressed = retry.listeners.click();
  assert.equal(probe.count, 1);
  assert.match(banner.textContent, /^Checking/);
  answer('offline'); await pressed;
  assert.match(banner.textContent, /Retrying automatically/);
});

/** Records every text the banner is given from now on. */
function announced(banner) {
  const texts = []; let text = banner.textContent;
  Object.defineProperty(banner, 'textContent', { get: () => text, set(value) { text = value; texts.push(value); } });
  return texts;
}
const CHECKING = 'Checking the control plane now…';
const RETRYING = 'Control plane unreachable or not ready. Retrying automatically…';

test('a successful Retry now goes from checking straight to back online', async () => {
  const { probe, phase, banner, retry, $ } = outage('online');
  phase(OFFLINE);
  const texts = announced(banner);
  await retry.listeners.click(); await settle();
  assert.equal($('refresh').clicks, 1);
  probe.busy = true; phase(OFFLINE); // The renderer repeats its old status during the reload.
  assert.deepEqual(texts, [CHECKING]);
  assert.equal(retry.attributes['aria-disabled'], 'true');
  probe.busy = false; phase(ONLINE);
  assert.deepEqual(texts, [CHECKING, 'Back online.']);
  assert.equal(retry.attributes['aria-disabled'], 'false');
});

test('a reload that fails after Retry now returns to automatic checks', async () => {
  const { probe, advance, phase, banner, retry } = outage('online');
  phase(OFFLINE);
  const texts = announced(banner);
  await retry.listeners.click();
  probe.result = 'offline'; phase(OFFLINE);
  assert.deepEqual(texts, [CHECKING, RETRYING]);
  assert.equal(retry.attributes['aria-disabled'], 'false');
  await advance(10000);
  assert.equal(probe.count, 2);
});

test('Retry now during an automatic reload reports how that reload ends', async () => {
  const { probe, advance, phase, banner, retry } = outage('online');
  phase(OFFLINE); await advance(5000);
  const texts = announced(banner);
  await retry.listeners.click();
  assert.equal(probe.count, 1, 'the reload is already asking');
  phase(OFFLINE);
  assert.deepEqual(texts, [CHECKING, RETRYING]);
  assert.equal(retry.attributes['aria-disabled'], 'false');
});

test('a failed automatic check also ends a reload that never reported', async () => {
  const { probe, advance, phase, banner, retry } = outage('online');
  phase(OFFLINE);
  await retry.listeners.click();
  probe.busy = true; probe.result = 'offline'; phase(OFFLINE); probe.busy = false;
  assert.equal(banner.textContent, CHECKING);
  await advance(10000);
  assert.equal(banner.textContent, RETRYING);
});

test('Retry now waits for the page\'s own request, then checks', async () => {
  const { probe, clock, advance, phase, banner, retry } = outage();
  probe.busy = true; phase(OFFLINE);
  const texts = announced(banner);
  await retry.listeners.click(); await advance(3000);
  assert.equal(probe.count, 0);
  assert.deepEqual(texts, [CHECKING], 'no result is claimed before a check');
  probe.busy = false; phase(OFFLINE); // The page's own request failed.
  await advance(500);
  assert.equal(probe.count, 1);
  assert.deepEqual(texts, [CHECKING, RETRYING]);
  await advance(9000); assert.equal(probe.count, 1, 'automatic checks keep their own delay');
  await advance(1000); assert.equal(probe.count, 2);
  probe.busy = true; await retry.listeners.click(); phase(ONLINE);
  assert.equal(banner.textContent, 'Back online.');
  assert.equal(retry.attributes['aria-disabled'], 'false');
  assert.equal(clock.timers.size, 1, 'only the message timer is left');
});

test('automatic checks do not change the announced message', async () => {
  const { advance, phase, banner } = outage();
  phase(OFFLINE);
  const texts = []; const text = banner.textContent;
  Object.defineProperty(banner, 'textContent', { get: () => text, set(value) { texts.push(value); } });
  await advance(60000);
  assert.deepEqual(texts, []);
});

test('hiding a focused Retry now moves focus to the workspace', () => {
  const { phase, retry, main } = outage();
  phase(OFFLINE); retry.focus(); phase(ONLINE);
  assert.equal(retry.hidden, true);
  assert.equal(Node.focused, main);
  const button = new Node('button'); phase(OFFLINE); button.focus(); phase(ONLINE);
  assert.equal(Node.focused, button, 'focus elsewhere is left alone');
});

test('the first connection is announced and marked busy', () => {
  const { $, banner, mutate } = shell();
  assert.equal(banner.textContent, 'Connecting to the control plane…');
  assert.equal($('projects').attributes['aria-busy'], 'true');
  mutate($('connection-status'), ONLINE);
  assert.equal(banner.textContent, '');
  assert.equal($('projects').attributes['aria-busy'], 'false');
});

test('only the open drawer is a modal dialog, with its own close button', () => {
  const { menu, aside, root } = shell();
  assert.equal(menu.attributes['aria-haspopup'], 'dialog');
  assert.equal(aside.attributes.role, undefined, 'the closed or wide sidebar stays a landmark');
  menu.listeners.click();
  assert.deepEqual([aside.attributes.role, aside.attributes['aria-modal']], ['dialog', 'true']);
  const [close] = aside.children;
  assert.equal(close.textContent, 'Close menu');
  close.listeners.click();
  assert.equal(root.dataset.drawer, 'closed');
  assert.deepEqual([aside.attributes.role, aside.attributes['aria-modal']], [undefined, undefined]);
  assert.equal(Node.focused, menu);
  assert.match(html, /<aside aria-label="[^"]+">/); // The dialog's name.
});

test('Tab cycles inside the open drawer and is left alone otherwise', () => {
  const { menu, aside, listeners, state } = shell();
  const [first] = aside.children;
  const middle = new Node('button'); const last = new Node('button');
  const disabled = new Node('button'); disabled.disabled = true;
  const unrendered = new Node('button'); unrendered.unrendered = true;
  aside.append(middle, last, disabled, unrendered);
  const tab = (from, shiftKey = false) => {
    let prevented = false; from.focus();
    listeners.keydown({ key: 'Tab', shiftKey, preventDefault() { prevented = true; } });
    return [prevented, Node.focused];
  };
  assert.deepEqual(tab(last), [false, last], 'closed');
  menu.listeners.click();
  assert.deepEqual(tab(last), [true, first]);
  assert.deepEqual(tab(first, true), [true, last]);
  assert.deepEqual(tab(middle), [false, middle]);
  assert.deepEqual(tab(aside), [false, aside]);
  assert.deepEqual(tab(aside, true), [true, last]);
  assert.deepEqual(tab(menu), [true, first], 'focus outside is brought back');
  state.dialogOpen = true;
  assert.deepEqual(tab(last), [false, last], 'an open dialog owns Tab');
});

test('truncated top bar titles keep their full text', () => {
  const { $, title, mutate } = shell();
  mutate($('project-title'), 'A very long project name');
  assert.equal(title.children[0].title, 'A very long project name');
});

test('the desktop page has a skip link, one main landmark and named navigation', () => {
  assert.match(html, /<body>\s*<a class="skip-link" href="#main-content">/);
  assert.match(html, /<main id="main-content" tabindex="-1">/);
  assert.equal(html.match(/<main\b/g).length, 1);
  for (const [nav] of html.matchAll(/<nav\b[^>]*>/g)) assert.match(nav, /aria-label=/);
});

const DEVICE_OFFLINE = 'This device is offline. What is on the screen may be out of date.';
const PAGE_FAILED = 'Something went wrong on this page. Records on the control plane are not affected. Reload the page to continue.';

test('losing the device network is said at once, without changing the connection', async () => {
  const { network, banner, root, windowListeners, probe, phase } = outage();
  assert.deepEqual([network.id, network.attributes.role, network.textContent], ['web-network', 'status', '']);
  windowListeners.offline();
  assert.equal(network.textContent, DEVICE_OFFLINE);
  assert.equal(root.dataset.webNetwork, 'offline');
  assert.equal(banner.textContent, '');
  assert.equal(root.dataset.webConnection, 'online');
  phase(OFFLINE);
  assert.equal(banner.textContent, RETRYING);
  windowListeners.online(); await settle();
  assert.equal(network.textContent, '');
  assert.equal('webNetwork' in root.dataset, false);
  assert.equal(probe.count, 1, 'the network coming back checks at once');
});

test('a page opened without a network says so', () => {
  assert.equal(shell({ onLine: false }).network.textContent, DEVICE_OFFLINE);
});

test('an offline page says how old it is', async () => {
  const { stale, advance, phase } = outage();
  assert.equal(stale.id, 'web-stale');
  assert.equal(stale.attributes.role, undefined, 'the banner already announces the outage');
  assert.equal(stale.hidden, true);
  phase(OFFLINE);
  assert.equal(stale.hidden, false);
  assert.equal(stale.textContent, 'Showing what was loaded by T+0. It may be out of date.');
  await advance(3000); phase(OFFLINE);
  assert.match(stale.textContent, /T\+0\./, 'being offline does not make it newer');
  phase(ONLINE); assert.equal(stale.hidden, true);
  phase(OFFLINE); assert.match(stale.textContent, /T\+3000\./);
  phase('Not connected'); assert.equal(stale.hidden, true);
});

test('a page that was never online has no age', () => {
  const { stale, mutate, $ } = shell();
  mutate($('connection-status'), OFFLINE);
  assert.equal(stale.hidden, true);
});

test('an unexpected error offers a reload without showing its own text', () => {
  const { failure, main, state, windowListeners } = outage();
  assert.deepEqual([failure.id, failure.attributes.role, failure.hidden], ['web-error', 'alert', true]);
  const [message, reload, dismiss] = failure.children;
  windowListeners.error({ message: 'secret detail', error: new Error('secret detail') });
  assert.equal(failure.hidden, false);
  assert.equal(message.textContent, PAGE_FAILED);
  assert.ok(failure.children.every(node => !node.textContent.includes('secret')));
  windowListeners.error({ message: 'again', error: null });
  assert.equal(failure.hidden, false);
  reload.listeners.click();
  assert.equal(state.reloads, 1);
  dismiss.focus(); dismiss.listeners.click();
  assert.equal(failure.hidden, true);
  assert.equal(Node.focused, main);
});

test('a rejection is reported only while online and not when it was a cancellation', () => {
  const { failure, phase, windowListeners } = outage();
  windowListeners.unhandledrejection({ reason: Object.assign(new Error('stopped'), { name: 'AbortError' }) });
  assert.equal(failure.hidden, true);
  phase(OFFLINE); windowListeners.unhandledrejection({ reason: new Error('unreachable') });
  assert.equal(failure.hidden, true);
  phase(ONLINE); windowListeners.unhandledrejection({ reason: undefined });
  assert.equal(failure.hidden, false);
});

test('a shell that cannot be installed leaves a message and a reload button', () => {
  const body = new Node('body'); let reloads = 0;
  showInstallFailure({ body, createElement: tag => new Node(tag) }, { location: { reload() { reloads++; } } });
  assert.equal(body.children.length, 1);
  const [message, reload] = body.children[0].children;
  assert.deepEqual([message.attributes.role, message.textContent], ['alert', PAGE_FAILED]);
  assert.deepEqual([reload.tagName, reload.textContent], ['button', 'Reload page']);
  reload.listeners.click();
  assert.equal(reloads, 1);
});

test('Reconnect keeps keyboard focus in the workspace and sign-out failures are announced', () => {
  const { panel, main, phase } = outage();
  phase('Not connected');
  const [status, reconnect] = panel.children;
  assert.equal(status.attributes.role, 'status');
  reconnect.focus(); phase('Not connected');
  assert.equal(Node.focused, reconnect, 'a panel that stays open keeps its focus');
  reconnect.listeners.click();
  assert.equal(panel.hidden, true);
  assert.equal(Node.focused, main);
});
