/** Small helpers shared by the campaigns, agents and health view modules.
 * They hold no authority and never touch the bridge; every node comes from the
 * injected `element` builder, which writes text with textContent only.
 */
export function shown(value) {
  if (value === null || value === undefined || value === '') return 'not recorded';
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

/** A code this client has no words for, as readable text. Anything that is not a plain code is
 * shown as it is. */
export function plainCode(value) {
  return typeof value === 'string' && /^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(value) ? value.replaceAll('_', ' ') : shown(value);
}

export function cents(value) {
  return typeof value === 'number' && Number.isFinite(value) ? `${value} cents` : 'not recorded';
}

export function isDigest(value) { return typeof value === 'string' && /^[0-9a-f]{64}$/.test(value); }

export function isRevision(value) { return Number.isSafeInteger(value) && value >= 1; }

export function table(element, caption, headers, rows) {
  const node = element('table', undefined, 'data-table');
  const head = element('thead'); const body = element('tbody'); const headings = element('tr');
  for (const header of headers) {
    const cell = element('th', header); cell.setAttribute('scope', 'col'); headings.append(cell);
  }
  head.append(headings);
  for (const row of rows) {
    const line = element('tr');
    for (const value of row) line.append(element('td', shown(value)));
    body.append(line);
  }
  node.append(element('caption', caption), head, body);
  const wrap = element('div', undefined, 'table-scroll'); wrap.append(node);
  return wrap;
}

/** Latest-request-wins guards. A reply is live only while the connection, project and
 * the newest request of the same name are all unchanged. */
export function createReads({ scope, current }) {
  const versions = new Map();
  return {
    begin(name) {
      const started = scope(); const version = (versions.get(name) ?? 0) + 1;
      versions.set(name, version);
      return { ...started, live: () => current(started) && versions.get(name) === version };
    },
    cancel() { for (const [name, version] of versions) versions.set(name, version + 1); },
  };
}

/** Command buttons grouped by the area that renders them. A button is usable only while
 * the workspace accepts changes, the identity may act, and its own command is not running. */
export function createFence(usable) {
  const groups = new Map(); const busy = new Set();
  const apply = () => {
    for (const buttons of groups.values()) {
      for (const button of buttons) button.disabled = busy.has(button) || !usable();
    }
  };
  return {
    apply,
    reset(group) { groups.set(group, new Set()); },
    add(group, button) {
      if (!groups.has(group)) groups.set(group, new Set());
      groups.get(group).add(button); button.disabled = busy.has(button) || !usable();
      return button;
    },
    async run(button, work) {
      if (busy.has(button)) return;
      busy.add(button); button.disabled = true;
      try { await work(); } finally { busy.delete(button); button.disabled = false; apply(); }
    },
  };
}
