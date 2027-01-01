/** MCP connectors administration view and the pending tool approvals block in Hosted agents.
 * Server names, tool descriptions, account labels, arguments and errors come from third
 * parties. They are untrusted data and are only ever written as text.
 */
import { createFence, createReads, isDigest, isRevision, shown, table } from './view-tools.mjs';
import { visibleText } from './plan-terms.mjs';
import { attentionConnections, attentionLabel, attentionText, connectionGaps, connectionNeed, connectionStateText, countText, grantGaps, HUB_AGENTS, HUB_CALL_PAGES, HUB_CONNECTORS, HUB_TEXT, mergeOverview, refusedStatus, summarizeAgents, summarizeAttention, summarizeCalls, summarizeConnections,
  summarizeConnectors, summarizeGrants, summarizeTools, toolGaps } from './mcp-hub-health.mjs';
import { activityView, approvalsView, mergePosture, POSTURE_APPROVALS, POSTURE_CALLS, POSTURE_GRANTS, POSTURE_TEXT, postureStatus, scopeView, summarizeActivity, summarizeApprovals, summarizeScope } from './mcp-hub-posture.mjs';

const PAGE = 200;
const CALL_PAGE = 100;
const GRANT_PROJECTS = 25;
const PERSONAL_GRANT_DAYS = 30;
const MAX_GRANT_TOOLS = 200;
const EFFECTS = ['read_only', 'write_idempotent', 'write_external', 'destructive_or_financial'];
const EFFECT_TEXT = {
  read_only: 'read only', write_idempotent: 'make changes that are safe to repeat',
  write_external: 'make changes other people can see', destructive_or_financial: 'make irreversible, administrative or paid changes',
};
// Strictest first. `default` follows the project's involvement level.
const APPROVAL_RULES = ['default', 'relaxed'];
const CONNECTABLE = ['admitted', 'active', 'degraded'];
// Connections without a sign-in: which connectors take one, and what only the root owner may send.
const DIRECT_AUTH = { none: 'no credential', static_token: 'sealed service token' };
const TAKES_CONNECTION = ['active', 'degraded'];
const REGISTERS = 'Only the root owner can register or confirm this connection. Nothing was sent.';
const ROOT_ONLY = new Map([['createMcpConnection', REGISTERS], ['confirmMcpConnection', REGISTERS],
  ['listProjectMcpCalls', 'Only the root owner can read the call audit. Nothing was sent.']]);
const SNAPSHOT_FIELDS = ['server_info', 'protocol_version', 'oauth_metadata_sha256'];
const INVISIBLE = /[\u00ad\u200b-\u200d\u2060-\u2064\ufeff]|\udb40[\udc00-\udfff]/g;

/** Untrusted text with control, direction-changing and zero-width characters made visible, so
 * what is reviewed is what the server sent. */
export function upstream(value) {
  return visibleText(shown(value)).replace(INVISIBLE, char => `\\u{${char.codePointAt(0).toString(16).toUpperCase()}}`);
}
function upstreamJson(value) { return JSON.stringify(value ?? null, null, 2).split('\n').map(upstream).join('\n'); }

/** The control plane admits only the root owner and enrolled people to these routes, and a
 * refusal ends the desktop session. */
export function isMcpOwner(identity) {
  return identity?.role === 'human' && ['local_owner', 'human_session'].includes(identity?.kind);
}

/** The root owner, not an enrolled person. */
export function isMcpRootOwner(identity) { return identity?.role === 'human' && identity?.kind === 'local_owner'; }

/** Whose permissions a connection, approval or ledger row uses. */
export function principalBadge(record) {
  const kind = record?.principal_kind ?? record?.connection_principal_kind;
  if (kind === 'service_account') return 'Service account';
  if (kind === 'user_delegated') return `Personal: ${upstream(record.owner_display_name ?? record.owner_principal_id ?? record.delegating_user_id)}`;
  return 'Unknown principal';
}

export function handshakeText(connector) {
  const last = connector?.last_handshake;
  if (!last) return 'never tested';
  const outcome = last.ok === true ? 'succeeded' : last.ok === false ? 'failed' : 'outcome unknown';
  return [`${outcome} at ${upstream(last.at)}`, last.error && upstream(last.error)].filter(Boolean).join(' · ');
}

/** True unless the change is known to be equal or stricter. */
export function loosens(tool, next) {
  const effect = EFFECTS.indexOf(tool?.effect_class); const rule = APPROVAL_RULES.indexOf(tool?.approval_rule);
  const nextRule = APPROVAL_RULES.indexOf(next.approval_rule);
  if (effect < 0 || EFFECTS.indexOf(next.effect_class) < effect) return true;
  return next.approval_rule !== tool?.approval_rule && (rule < 0 || nextRule < 0 || nextRule > rule);
}

function flatten(value, path, rows) {
  if (value && typeof value === 'object' && Object.keys(value).length) {
    for (const key of Object.keys(value).sort()) flatten(value[key], [...path, key], rows);
  } else rows.set(JSON.stringify(path), { path, text: value === undefined ? undefined : JSON.stringify(value) });
  return rows;
}
function fieldChanges(before, after) {
  const old = flatten(before, [], new Map()); const next = flatten(after, [], new Map()); const rows = [];
  for (const key of new Set([...old.keys(), ...next.keys()])) {
    const left = old.get(key)?.text; const right = next.get(key)?.text;
    if (left !== right) rows.push([(old.get(key) ?? next.get(key)).path.join(' / ') || 'value', left ?? 'absent', right ?? 'absent']);
  }
  return rows;
}
// A repeated tool name gets its own row; otherwise one declaration would hide the other.
function toolsByName(snapshot) {
  const tools = new Map(); const seen = new Map();
  for (const tool of snapshot?.tools ?? []) {
    const name = shown(tool?.name); const count = (seen.get(name) ?? 0) + 1; seen.set(name, count);
    tools.set(count === 1 ? name : `${name} (duplicate ${count})`, tool);
  }
  return tools;
}

function hostSet(snapshot) { return new Set(Array.isArray(snapshot?.tls_host_set) ? snapshot.tls_host_set.map(shown) : []); }

/** Field-level differences as [subject, field, before, after], as raw untrusted text. */
export function snapshotDiff(before, after) {
  const rows = [];
  for (const field of SNAPSHOT_FIELDS) for (const row of fieldChanges(before?.[field], after?.[field])) rows.push([`connector ${field}`, ...row]);
  // Hosts are a set: an added or removed host is one row, and their order means nothing.
  const oldHosts = hostSet(before); const nextHosts = hostSet(after);
  for (const host of [...new Set([...oldHosts, ...nextHosts])].sort()) {
    if (!nextHosts.has(host)) rows.push(['connector tls_host_set', host, 'present', 'removed']);
    else if (!oldHosts.has(host)) rows.push(['connector tls_host_set', host, 'absent', 'added']);
  }
  const old = toolsByName(before); const next = toolsByName(after);
  for (const name of new Set([...old.keys(), ...next.keys()])) {
    if (!next.has(name)) rows.push([name, 'tool', 'present', 'removed']);
    else {
      if (!old.has(name)) rows.push([name, 'tool', 'absent', 'added']);
      for (const row of fieldChanges(old.get(name), next.get(name))) rows.push([name, ...row]);
    }
  }
  return rows;
}

/** What a grant allows and as whom, in plain words, before it is created. */
export function grantSummary(body, { connection, connectorName, projectName }) {
  const personal = connection.principal_kind === 'user_delegated';
  const tools = body.tool_names ? `the tools ${body.tool_names.join(', ')}` : `every tool in the class ${body.tool_class}`;
  const lines = [
    `Agent ${body.agent_principal_id} may use ${tools} of ${upstream(connectorName)} in project ${upstream(projectName)}.`,
    `It can ${EFFECT_TEXT[body.max_effect_class]}, at most ${body.max_calls_per_day} call(s) a day, until ${body.expires_at}.`,
    personal ? `It acts as ${principalBadge(connection).slice('Personal: '.length)} (${upstream(connection.external_account_label)}). The outside service sees that person, not a bot.`
      : `It acts as the service account ${upstream(connection.external_account_label)}.`,
    body.allow_unattended ? 'It may read while nobody is directing the run.' : 'It has no unattended use beyond what policy already allows.',
    'Tool approvals and stricter project, agent or connector limits still apply. The terms cannot be edited later, only revoked.',
  ];
  if (personal) lines.push('Anything it reads through this personal account can appear in run logs and reports that others in the project can see.');
  return lines;
}

// Answers that prove a request created nothing. Any other failure leaves its outcome open.
const REFUSED = /^(?:Refused \([a-z0-9_]+\):|Control request failed \((?:404|422)\)\.)/;

/** Whether this grant is the one that the sent request asked for. Tool order means nothing. */
function madeBy(grant, projectId, sent) {
  const names = list => (Array.isArray(list) ? JSON.stringify([...list].sort()) : null);
  const { body } = sent;
  return sent.projectId === projectId && names(grant.tool_names) === names(body.tool_names) && (grant.tool_class ?? null) === (body.tool_class ?? null)
    && ['agent_principal_id', 'connection_id', 'max_effect_class', 'max_calls_per_day', 'allow_unattended'].every(name => grant[name] === body[name])
    && Date.parse(grant.expires_at) === Date.parse(body.expires_at);
}

/** Shared by both views: owner-only calls, commands and buttons. `settled` hears of each command that
 * reached the bridge once it has ended, with its error or null. */
function createTools(tools, settled = () => {}) {
  const { api, element, guarded, command, canMutate, scope, current, identity } = tools;
  const isOwner = () => isMcpOwner(identity()); const isRootOwner = () => isMcpRootOwner(identity());
  const fence = createFence(() => canMutate() && isOwner());
  const reads = createReads({ scope, current });
  // Checked before every call to the bridge, so no handler can send an owner route for another identity.
  const permit = method => {
    if (!isOwner()) throw new Error('MCP connectors need the owner credential or an enrolled person. Nothing was sent.');
    if (ROOT_ONLY.has(method) && !isRootOwner()) throw new Error(ROOT_ONLY.get(method));
  };
  const ask = async (method, ...args) => { permit(method); return api[method](...args); };
  return {
    isOwner, isRootOwner, fence, reads, permit, ask,
    muted: text => element('p', text, 'muted'),
    send: (request, method, args, body) => command([method, ...args].join(':'), body,
      async (id, key) => {
        permit(method);
        try {
          const result = await api[method](id, ...args, body, key); settled(request, method, null);
          return result;
        } catch (error) { settled(request, method, error); throw error; }
      }, request.live),
    act(group, label, handler, mutation = true) {
      const button = element('button', label); button.type = 'button';
      button.addEventListener('click', () => guarded(() => (mutation ? fence.run(button, handler) : handler())));
      return mutation ? fence.add(group, button) : button;
    },
  };
}
function rows(response, name) {
  if (!Array.isArray(response?.[name])) throw new Error(`The control plane did not return MCP ${name}.`);
  return response[name];
}
const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const partial = (response, count, size) => response.next_offset != null || count >= size;

export function createMcpConnectorsView(tools) {
  const { api, $, element, recordFields, disclosure, guarded, notice, current, identity } = tools;
  const { isOwner, isRootOwner, fence, reads, permit, ask, send, act, muted } = createTools(tools, commandSettled);
  let connectors = []; let links = []; let grantTools = []; let selected = null; let action = null; let matrix = null; let reviewed = null; let audit = null;
  // The overview, the project it was read for, and the two lists as last read: `{ list, more, readAt }`, with
  // `error` when a later read failed. `began` and `listBegan`: when the last read and the read of the list
  // began on `clock`, which only orders events of this page. `drawn`: the lists that the page shows.
  let overview = null; let overviewScope = null; let overviewChanged = false; const listed = { connectors: null, connections: null }; const drawn = {};
  let clock = 0; let clearedAt = 0;
  // Who this page was read for, also after a refused overview. Only the root owner may see what the call audit holds.
  let pageReader = null; const reader = () => { const who = identity(); return JSON.stringify([who?.role, who?.kind, who?.principalId]); };
  // "Scope posture & recent activity": read, shown and cleared together with the overview.
  let posture = null; let postureChanged = false;
  // The "Needs attention" filter, shared by the overview and the connections. `linkPart`: the connections
  // as the page shows them, `{ value, old, readAt }`. `linkCards`: each card with whether it needs a person.
  let attentionOnly = false; let overviewRead = false; let linkPart = null; let linkCards = [];
  // Commands of this page that changed something, or may have. A load compares it, so that a change made meanwhile is not lost.
  let changes = 0;

  // Grants sent without a confirmed answer: their terms, with the request that was sent. The same terms
  // must carry the same expiry, or a retry would be a new request and could create a second grant.
  const unanswered = new Map();

  const me = () => identity()?.principalId;
  const connectorName = id => connectors.find(item => item.connector_id === id)?.display_name ?? id;
  const ownPersonal = connection => connection.principal_kind === 'user_delegated' && Boolean(me()) && connection.owner_principal_id === me();
  /** Why this identity cannot grant this connection, or null. The control plane decides again. */
  function grantBlock(connection) {
    if (connection.state === 'pending') return 'This connection is pending. Nothing can be granted on it until it is confirmed.';
    if (connection.state !== 'active') return `This connection is ${upstream(connection.state)}, so nothing new can be granted on it.`;
    if (connection.principal_kind === 'service_account') return isRootOwner() ? null : 'Only the root owner can grant a service account.';
    return ownPersonal(connection) ? null : 'Only the person this connection belongs to can grant it. The root owner can still revoke its grants.';
  }
  const choices = (label, values, value) => {
    const wrap = element('label', label); const select = element('select');
    for (const option of new Set([...(value ? [value] : []), ...values])) { const node = element('option', upstream(option)); node.value = option; select.append(node); }
    select.value = value ?? values[0]; wrap.append(select);
    return { wrap, select };
  };

  // One dialog for every decision that needs a reason or an explicit confirmation.
  function openAction({ title, effect, submit, confirm = null, reason = true, account = false, run }) {
    action = { ...reads.begin('action'), confirm, reason, account, run };
    $('mcp-action-heading').textContent = title; $('mcp-action-effect').textContent = effect; $('mcp-action-submit').textContent = submit;
    $('mcp-action-confirm-label').hidden = !confirm; $('mcp-action-confirm-text').textContent = confirm ?? ''; $('mcp-action-confirm').checked = false;
    $('mcp-action-account-label').hidden = !account; $('mcp-action-account').value = '';
    $('mcp-action-reason-label').hidden = !reason; $('mcp-action-reason').value = '';
    fence.apply(); $('mcp-action-dialog').showModal();
  }
  async function submitAction() {
    const request = action; const reason = $('mcp-action-reason').value.trim();
    if (!request?.live()) throw new Error('This request is no longer current. Open it again.');
    // Never trimmed or filled in: the control plane compares what was typed.
    const label = $('mcp-action-account').value;
    if (request.account && !label.trim()) throw new Error('Type the account label.');
    if (request.reason && !reason) throw new Error('Give a reason.');
    if (request.confirm && !$('mcp-action-confirm').checked) throw new Error('Tick the confirmation first.');
    await request.run(request, request.account ? label : reason);
    if (!request.live()) return;
    action = null; $('mcp-action-dialog').close();
  }
  /** A command without a definite refusal may have been applied, also when its reply was lost or this page
   * no longer waits for it. A test can change a connector and its tools even when it fails. */
  function commandSettled(request, method, error) {
    if (error && method !== 'testMcpConnector' && REFUSED.test(error.message)) return;
    changes += 1;
    if (!current(request)) return;
    if (overview) { overviewChanged = true; overviewStatus(); showAttention(); }
    if (posture) { postureChanged = true; showPostureStatus(); }
  }
  // A failed refresh must not read as a failed command, which would invite a second one.
  async function recorded(request, message, ...refreshes) {
    if (!current(request)) return;
    notice(message);
    const failed = (await Promise.allSettled(refreshes.map(refresh => refresh()))).some(result => result.status === 'rejected');
    if (failed && current(request)) notice(`${message} The page could not be refreshed; what it shows may be stale.`);
  }

  /** Reads one of the two lists and keeps what the overview needs of it. After a failed read the last good
   * list stays next to the error, so that the overview counts what the page shows. */
  async function readListed(name, read, load) {
    const began = ++clock;
    // A read that a later one replaced still counts until the later one answers.
    const keep = found => {
      if (read.live() || (current(read) && began > clearedAt && !(listed[name]?.began > began))) listed[name] = { ...found, began };
    };
    try { keep({ ...await load(), listBegan: began, readAt: new Date().toISOString() }); }
    catch (error) { keep({ ...listed[name], error }); throw error; }
  }
  /** Reads a list and draws it. When the read fails, the last good list is drawn if it is not on the page
   * yet: its own read may have been replaced by the one that failed. */
  async function showListed(name, read, load, draw) {
    try { await readListed(name, read, load); } catch (error) {
      if (read.live() && listed[name]?.list && listed[name].list !== drawn[name]) draw(listed[name]);
      throw error;
    }
    if (read.live()) draw(listed[name]);
  }

  async function loadDirectory() {
    const read = reads.begin('directory');
    await showListed('connectors', read, async () => ({ list: rows(await ask('listMcpConnectors', read.connectionId), 'connectors'), more: false }), drawDirectory);
  }
  function drawDirectory({ list }) {
    drawn.connectors = list; connectors = list.filter(isRecord);
    $('mcp-directory').replaceChildren(...connectors.map(connector => {
      const card = element('article', undefined, 'card');
      card.append(element('span', upstream(connector.state), 'tag'), element('h3', upstream(connector.display_name)),
        recordFields([['Source', connector.kind === 'catalog' ? 'Reviewed catalog entry' : 'Custom, registered by the owner'],
          ['Last handshake', handshakeText(connector)], ['Pinned digest', upstream(connector.admission_digest)], ['Last use', upstream(connector.last_used_at)]]));
      if (connector.state_reason) card.append(element('p', upstream(connector.state_reason)));
      card.append(act('directory', 'Open connector', () => open(connector.connector_id), false));
      return card;
    }));
    if (!list.length) $('mcp-directory').append(muted('No connector is registered.'));
    if (list.length > connectors.length) $('mcp-directory').append(muted(`${list.length - connectors.length} unreadable connector record(s) are not shown.`));
    renderConnectionChoices();
  }

  const connectionTarget = () => connectors.find(item => item.connector_id === $('mcp-connection-connector').value);
  function showSealedFields() {
    // Disabled too: a hidden field must neither hold up the form nor be sent.
    const sealed = connectionTarget()?.auth_mode === 'static_token';
    $('mcp-connection-sealed').hidden = $('mcp-connection-sealed').disabled = !sealed;
  }
  function renderConnectionChoices() {
    const select = $('mcp-connection-connector'); const kept = select.value;
    const usable = connectors.filter(item => Object.hasOwn(DIRECT_AUTH, item.auth_mode) && TAKES_CONNECTION.includes(item.state));
    const option = (value, text) => { const node = element('option', text); node.value = value; return node; };
    select.replaceChildren(option('', usable.length ? 'Choose a connector' : 'No active connector takes a connection without a sign-in'),
      ...usable.map(item => option(item.connector_id, `${upstream(item.display_name)} (${upstream(item.connector_id)}) · ${DIRECT_AUTH[item.auth_mode]}`)));
    select.value = usable.some(item => item.connector_id === kept) ? kept : '';
    showSealedFields();
  }

  async function registerConnection() {
    const read = reads.begin('connection'); const text = id => $(id).value.trim(); const connector = connectionTarget();
    if (!connector) throw new Error('Choose a connector.');
    const label = $('mcp-connection-label').value; const hash = text('mcp-connection-hash');
    if (!label.trim()) throw new Error('Enter the account label.');
    const scopes = [...new Set($('mcp-connection-scopes').value.split('\n').map(scope => scope.trim()).filter(Boolean))];
    const body = { connector_id: connector.connector_id, principal_kind: $('mcp-connection-kind').value, external_account_label: label,
      ...(hash ? { external_account_hash: hash } : {}), ...(scopes.length ? { granted_scopes: scopes } : {}) };
    if (connector.auth_mode === 'static_token') {
      const expires = text('mcp-connection-expires');
      body.secret = { secret_version: Number(text('mcp-connection-secret-version')), kek_id: text('mcp-connection-kek'),
        secret_blob_sha256: text('mcp-connection-blob'), ...(expires ? { secret_expires_at: expires } : {}) };
    }
    const made = await send(read, 'createMcpConnection', [], body);
    if (!read.live()) return;
    // A retry after a lost reply is answered with the first request's connection, as it is now.
    if (made?.state !== 'pending') {
      await recorded(read, `This request had already been recorded, and its connection is now ${upstream(made?.state)}. Register again to make a new one.`, loadConnections);
      return;
    }
    $('mcp-connection-form').reset(); showSealedFields();
    await recorded(read, 'Connection registered. It is pending, and nothing can be granted on it until you confirm it.', loadConnections);
  }

  function openConfirmation(connection) {
    openAction({ title: 'Confirm connection', submit: 'Confirm connection', reason: false, account: true,
      effect: `Makes this connection to ${upstream(connectorName(connection.connector_id))} active, so that it can be granted to an agent. Type its account label exactly. The label is your own statement: the server is not asked which account it is.`,
      run: async (request, label) => {
        const result = await send(request, 'confirmMcpConnection', [connection.connection_id], { expected_account_label: label });
        await recorded(request, result?.state === 'active' ? 'Connection confirmed.' : `The confirmation had already been recorded. The connection is now ${upstream(result?.state)}.`, refreshConnections);
      } });
  }

  async function register() {
    const read = reads.begin('register'); const text = id => $(id).value.trim(); let body;
    if ($('mcp-register-kind').value === 'catalog') body = { kind: 'catalog', catalog_key: text('mcp-register-catalog-key') };
    else {
      const hosts = $('mcp-register-hosts').value.split(/[\s,]+/).filter(Boolean);
      body = { kind: 'custom', slug: text('mcp-register-slug'), display_name: text('mcp-register-name'), endpoint_url: text('mcp-register-endpoint'),
        auth_mode: $('mcp-register-auth').value, egress_destinations: hosts.map(host => ({ host, port: 443 })) };
    }
    await send(read, 'createMcpConnector', [], body);
    if (!read.live()) return;
    $('mcp-register-form').reset();
    await recorded(read, 'Connector registered as a draft. Agents cannot use it.', loadDirectory);
  }

  async function open(id) {
    const read = reads.begin('connector');
    if (selected !== id) { reads.begin('test'); $('mcp-test-result').replaceChildren(); $('mcp-oauth-status').textContent = ''; }
    selected = id; $('mcp-connector-panel').hidden = false;
    for (const area of ['mcp-connector-detail', 'mcp-tools', 'mcp-snapshots']) $(area).replaceChildren();
    $('mcp-connector-title').textContent = 'Reading connector…';
    let connector; let history;
    try {
      [connector, history] = await Promise.all([ask('getMcpConnector', read.connectionId, id), ask('listMcpConnectorSnapshots', read.connectionId, id)]);
    } catch (error) {
      if (read.live()) $('mcp-connector-title').textContent = 'Could not load this connector. Refresh to retry.';
      throw error;
    }
    if (!read.live()) return;
    if (connector?.connector_id !== id) throw new Error('The control plane returned a different connector.');
    fence.reset('connector');
    renderConnector(connector); renderTools(connector); renderSnapshots(connector, rows(history, 'snapshots'));
  }

  function renderConnector(connector) {
    const id = connector.connector_id; const usable = isRevision(connector.revision);
    $('mcp-connector-title').textContent = upstream(connector.display_name);
    const hosts = (connector.egress_destinations ?? []).map(item => `${upstream(item?.host)}:${upstream(item?.port)}`);
    const actions = element('div', undefined, 'decision-actions');
    if (connector.state !== 'revoked') actions.append(act('connector', 'Test connection', () => test(id)));
    if (connector.state === 'draft' && usable && isDigest(connector.admission_digest)) actions.append(act('connector', 'Admit connector', async () => openAction({
      title: 'Admit connector', submit: 'Admit connector', reason: false,
      effect: `Admits ${upstream(connector.display_name)} at the exact digest ${connector.admission_digest}. This grants no agent anything.`,
      confirm: 'I understand that every read sends its results to the model provider the agent uses.',
      run: async request => {
        await send(request, 'admitMcpConnector', [id], { expected_revision: connector.revision, expected_admission_digest: connector.admission_digest, acknowledge_data_flow: true });
        await recorded(request, 'Admission recorded.', loadDirectory, () => open(id));
      } })));
    if (connector.state !== 'revoked' && usable) actions.append(act('connector', 'Revoke connector', async () => openAction({
      title: 'Revoke connector', submit: 'Revoke permanently', effect: 'Permanent. Destroys its stored secrets and revokes every connection and grant that uses it.',
      run: async (request, reason) => {
        await send(request, 'revokeMcpConnector', [id], { expected_revision: connector.revision, reason });
        await recorded(request, 'Connector revoked.', loadDirectory, refreshConnections, () => open(id));
      } })));
    if (connector.auth_mode === 'oauth_pkce' && connector.kind === 'catalog' && CONNECTABLE.includes(connector.state)) {
      actions.append(act('connector', 'Connect a service account', () => signIn(id, 'service_account')),
        act('connector', 'Connect as yourself', () => signIn(id, 'user_delegated')));
    }
    $('mcp-connector-detail').replaceChildren(recordFields([['State', upstream(connector.state)], ['Last handshake', handshakeText(connector)],
      ['Endpoint', upstream(connector.endpoint_url)], ['Sign-in', upstream(connector.auth_mode)], ['Authorization endpoint', upstream(connector.oauth_authorization_endpoint)],
      ['Allowed hosts', hosts.join(', ') || 'not recorded'], ['Pinned digest', upstream(connector.admission_digest)], ['Last use', upstream(connector.last_used_at)]]), actions);
    if (connector.auth_mode === 'static_token') $('mcp-connector-detail').append(muted('Tokens for this connector are entered on the control host through protected enrollment, never in this page.'));
  }

  function renderTools(connector) {
    const list = Array.isArray(connector.tools) ? connector.tools : [];
    $('mcp-tools').replaceChildren(...list.map(tool => {
      const card = element('article', undefined, 'card');
      const effect = choices('Effect class', EFFECTS, tool.effect_class); const rule = choices('Approval rule', APPROVAL_RULES, tool.approval_rule);
      card.append(element('span', tool.quarantined ? 'quarantined' : tool.enabled === false ? 'disabled' : upstream(tool.effect_class), 'tag'),
        element('h3', upstream(tool.exposed_name ?? tool.upstream_name)), element('p', upstream(tool.description), 'agent-text'),
        recordFields([['Name on the server', upstream(tool.upstream_name)], ['Effect class', upstream(tool.effect_class)], ['Approval rule', upstream(tool.approval_rule)],
          ['After an unknown outcome', upstream(tool.idempotency_mode)]]));
      if (connector.state !== 'revoked' && isRevision(connector.revision)) card.append(effect.wrap, rule.wrap, act('connector', 'Save policy', () => savePolicy(connector, tool, effect.select.value, rule.select.value)));
      return card;
    }));
    if (!list.length) $('mcp-tools').append(muted('No tools are recorded. Test the connection to read them.'));
  }

  async function savePolicy(connector, tool, effect_class, approval_rule) {
    const id = connector.connector_id; const change = { upstream_name: tool.upstream_name, effect_class, approval_rule };
    if (effect_class === tool.effect_class && approval_rule === tool.approval_rule) throw new Error('Change the effect class or approval rule first.');
    const save = async (request, body) => {
      await send(request, 'updateMcpConnectorToolPolicy', [id], body);
      await recorded(request, 'Tool policy recorded.', () => open(id));
    };
    const body = { expected_revision: connector.revision, tools: [change] };
    if (!loosens(tool, change)) { await save(reads.begin('policy'), body); return; }
    openAction({ title: 'Loosen tool policy', submit: 'Loosen policy', reason: false,
      effect: `${upstream(tool.upstream_name)}: effect class ${upstream(tool.effect_class)} becomes ${effect_class}; approval rule ${upstream(tool.approval_rule)} becomes ${upstream(approval_rule)}.`,
      confirm: 'The account behind this connector cannot do more than the lower class describes, and I accept fewer checks.',
      run: request => save(request, { ...body, confirm_loosening: true }) });
  }

  function renderSnapshots(connector, snapshots) {
    const ordered = [...snapshots].sort((left, right) => (right.seq ?? 0) - (left.seq ?? 0));
    $('mcp-snapshots').replaceChildren(...ordered.map(snapshot => {
      const card = element('article', undefined, 'card');
      card.append(element('span', upstream(snapshot.status), 'tag'), element('h3', `Snapshot ${upstream(snapshot.seq)}`),
        recordFields([['Captured', upstream(snapshot.captured_at)], ['Digest', upstream(snapshot.upstream_catalog_sha256)], ['Reviewed by', upstream(snapshot.reviewed_by)]]));
      if (snapshot.status !== 'pending_review') return card;
      const base = ordered.find(item => item.status === 'approved' && item.seq < snapshot.seq) ?? null;
      const complete = Array.isArray(snapshot.tools) && (!base || Array.isArray(base.tools)) && isDigest(snapshot.upstream_catalog_sha256);
      if (!complete) { card.append(muted('The control plane did not return the full snapshot, so it cannot be reviewed here. It stays quarantined.')); return card; }
      const changes = snapshotDiff(base, snapshot).map(row => row.map(upstream));
      card.append(muted(base ? `Compared with approved snapshot ${upstream(base.seq)}.` : 'No approved snapshot exists yet; everything is new.'),
        changes.length ? table(element, 'Changes to review', ['Subject', 'Field', 'Before', 'After'], changes) : muted('No declared field differs.'));
      for (const [decision, label, effect] of [
        ['approve', 'Approve snapshot', 'Agents will see exactly these tool descriptions and schemas. Approval does not vouch for how the server behaves.'],
        ['reject', 'Keep quarantined', 'The changed tools stay unavailable to agents.']]) {
        card.append(act('connector', label, async () => openAction({ title: label, submit: label, effect,
          run: async (request, reason) => {
            await send(request, 'reviewMcpConnectorSnapshot', [connector.connector_id, snapshot.snapshot_id], { decision, expected_catalog_sha256: snapshot.upstream_catalog_sha256, reason });
            await recorded(request, 'Snapshot review recorded.', loadDirectory, () => open(connector.connector_id));
          } })));
      }
      return card;
    }));
    if (!snapshots.length) $('mcp-snapshots').append(muted('No snapshot has been captured.'));
  }

  async function test(id) {
    const read = reads.begin('test'); const live = () => read.live() && selected === id;
    $('mcp-test-result').replaceChildren(muted('Contacting the server…'));
    let result;
    try { result = await send(read, 'testMcpConnector', [id], {}); } catch (error) {
      if (live()) $('mcp-test-result').replaceChildren(element('p', `No test result: ${upstream(error.message)}`));
      throw error;
    }
    if (!live()) return;
    const passed = result?.ok === true; const box = $('mcp-test-result');
    box.replaceChildren(element('p', passed ? 'Handshake and tool list succeeded. No tool was called.' : 'The test did not succeed.'),
      recordFields([['Server', upstream(result?.server_info)], ['Protocol', upstream(result?.protocol_version)]]));
    if (!passed) box.append(element('p', `Error: ${upstream(result?.error)}`));
    if (Array.isArray(result?.tools)) box.append(table(element, `${result.tools.length} tool(s) listed`, ['Tool', 'Description'], result.tools.map(tool => [upstream(tool?.name), upstream(tool?.description)])));
    await loadDirectory();
  }

  async function signIn(id, principal_kind, connection_id) {
    const read = reads.begin('oauth');
    // Checked first so that no sign-in is started in vain. The bridge reads the pin again itself.
    const connector = await ask('getMcpConnector', read.connectionId, id);
    if (!read.live()) return;
    if (connector?.connector_id !== id || !connector.oauth_authorization_endpoint) throw new Error('This connector has no pinned authorization endpoint. Nothing was opened.');
    const flow = await send(read, 'startMcpOAuth', [id], { principal_kind, ...(connection_id ? { connection_id } : {}) });
    if (!read.live()) return;
    if (typeof flow?.authorization_url !== 'string') throw new Error('The control plane did not return a sign-in address.');
    await ask('openMcpOAuthUrl', read.connectionId, id, flow.authorization_url);
    if (!read.live()) return;
    $('mcp-oauth-status').textContent = 'The sign-in page was opened. Finish there, then refresh connections here and confirm the account. Nothing is connected until you confirm.';
    await loadConnections();
  }

  async function loadConnections() {
    const read = reads.begin('connections');
    await showListed('connections', read, async () => {
      const response = await ask('listMcpConnections', read.connectionId, { offset: 0, limit: PAGE }); const found = rows(response, 'connections');
      return { list: found, more: partial(response, found.length, PAGE) };
    }, drawConnections).catch(error => { if (read.live()) connectionsOld(); throw error; });
  }
  function drawConnections({ list, more, readAt }) {
    drawn.connections = list; const connections = links = list.filter(isRecord);
    fence.reset('connections'); linkCards = connections.map(connection => ({ card: renderConnection(connection), need: connectionNeed(connection) }));
    $('mcp-connections').replaceChildren(...linkCards.map(item => item.card));
    linkPart = { value: attentionConnections(list, more), old: false, readAt };
    if (!list.length) $('mcp-connections').append(muted('No account is connected.'));
    if (list.length > connections.length) $('mcp-connections').append(muted(`${list.length - connections.length} unreadable connection record(s) are not shown.`));
    if (more) $('mcp-connections').append(muted(`Only the first ${list.length} connections are shown.`));
    showAttention();
  }

  // The open grants follow, because what may be granted depends on the state of the connection.
  async function refreshConnections() {
    await loadConnections();
    if (matrix) await openGrants(matrix.connection);
  }

  function renderConnection(connection) {
    const id = connection.connection_id; const card = element('article', undefined, 'card');
    const connector = connectors.find(item => item.connector_id === connection.connector_id); const flow = connection.pending_flow;
    card.append(element('span', principalBadge(connection), 'tag'), element('h3', upstream(connection.external_account_label)),
      recordFields([['Connector', upstream(connectorName(connection.connector_id))], ['State', upstream(connection.state)],
        ['Scopes', (Array.isArray(connection.granted_scopes) ? connection.granted_scopes : []).map(upstream).join(', ') || 'none recorded'], ['Expires', upstream(connection.secret_expires_at)]]));
    // In words too, so that the highlight does not depend on color.
    const need = connectionNeed(connection);
    if (need) { card.dataset.attention = 'true'; card.append(element('p', `Needs attention: ${need}.`)); }
    if (flow?.external_account_label && Boolean(me()) && flow.initiating_principal_id === me()) {
      card.append(element('p', `Connected as ${upstream(flow.external_account_label)}. Confirm only if this is the account you signed in with.`),
        act('connections', 'Confirm this account', async () => {
          const read = reads.begin('confirm');
          await send(read, 'confirmMcpOAuthFlow', [flow.flow_id], { expected_account_label: flow.external_account_label });
          if (read.live()) $('mcp-oauth-status').textContent = '';
          await recorded(read, 'Account confirmed.', loadConnections, loadDirectory);
        }));
    }
    if (connection.state === 'revoked') return card;
    // An OAuth connection is confirmed through its own sign-in, above. An enrolled person is never
    // sent another one: it belongs to the root owner or to nobody.
    if (connection.state === 'pending' && !flow && isRootOwner() && Object.hasOwn(DIRECT_AUTH, connector?.auth_mode)) {
      card.append(act('connections', 'Confirm connection', async () => openConfirmation(connection)));
    }
    if (connector?.auth_mode === 'oauth_pkce' && CONNECTABLE.includes(connector.state) && (connection.principal_kind === 'service_account' || ownPersonal(connection))) {
      card.append(act('connections', 'Sign in again', () => signIn(connection.connector_id, connection.principal_kind, id)));
    }
    card.append(act('connections', 'Show grants', () => openGrants(connection), false),
      act('connections', 'Revoke connection', async () => openAction({ title: 'Revoke connection', submit: 'Revoke connection',
        effect: `Destroys the stored secret for ${principalBadge(connection)} (${upstream(connection.external_account_label)}) and revokes every grant that uses it.`,
        run: async (request, reason) => {
          const result = await send(request, 'revokeMcpConnection', [id], { reason });
          const upstreamFailed = result?.upstream_revocation === 'failed' ? ' The service itself did not confirm revocation; remove the access there too.' : '';
          await recorded(request, `Connection revoked.${upstreamFailed}`, refreshConnections);
        } })));
    return card;
  }

  function showGrantSelector() {
    const byClass = $('mcp-grant-selector').value === 'class';
    $('mcp-grant-names').hidden = byClass; $('mcp-grant-class-label').hidden = !byClass;
  }
  // Only a tool with a recorded policy can be granted by name, under the name the agent sees.
  function renderGrantTools(record) {
    const kept = grantTools.filter(item => item.input.checked).map(item => item.tool.exposed_name);
    const tools = Array.isArray(record?.tools) ? record.tools.filter(tool => tool?.policy_set === true) : [];
    grantTools = tools.map(tool => {
      const input = element('input'); input.type = 'checkbox'; input.checked = kept.includes(tool.exposed_name);
      const label = element('label'); const state = tool.quarantined ? ' · quarantined' : tool.enabled ? '' : ' · disabled';
      label.append(input, element('span', `${upstream(tool.exposed_name)} · ${upstream(tool.effect_class)}${state}`));
      return { tool, input, label };
    });
    $('mcp-grant-tools').replaceChildren(...(grantTools.length ? grantTools.map(item => item.label)
      : [muted(record ? 'This connector has no tool with a saved policy yet, so none can be granted by name.' : 'Could not read the tools of this connector. Refresh to retry.')]));
  }

  async function openGrants(shownConnection) {
    const read = reads.begin('grants'); const id = shownConnection.connection_id;
    const connection = links.find(item => item.connection_id === id) ?? shownConnection;
    // Refreshing the same connection keeps what was chosen in the form.
    const same = matrix?.connection.connection_id === id;
    const chosen = same ? $('mcp-grant-project').value : null;
    matrix = { connection, projects: same ? matrix.projects : [] }; clearReview();
    if (!same) { grantTools = []; $('mcp-grant-tools').replaceChildren(); }
    $('mcp-grants-panel').hidden = false; $('mcp-grants-title').textContent = `Grants: ${principalBadge(connection)} · ${upstream(connection.external_account_label)}`;
    $('mcp-grants').replaceChildren(muted('Reading grants…'));
    const blocked = grantBlock(connection);
    $('mcp-grant-form').hidden = Boolean(blocked); $('mcp-grant-blocked').hidden = !blocked; $('mcp-grant-blocked').textContent = blocked ?? '';
    $('mcp-grants-person-only').hidden = isRootOwner(); showGrantSelector();
    const [response, record] = await Promise.all([ask('projects', read.connectionId, { offset: 0, limit: 100 }),
      blocked ? null : ask('getMcpConnector', read.connectionId, connection.connector_id).catch(() => null)]);
    if (!read.live()) return;
    if (!blocked) renderGrantTools(record?.connector_id === connection.connector_id ? record : null);
    const all = rows(response, 'projects');
    const projects = [read.project, ...all.filter(item => item.id !== read.project.id)].slice(0, GRANT_PROJECTS);
    const replies = await Promise.allSettled(projects.map(project => ask('listProjectMcpGrants', read.connectionId, project.id, { connectionId: id, status: 'active', offset: 0, limit: PAGE })));
    if (!read.live()) return;
    const columns = projects.map((project, index) => {
      const reply = replies[index]; const grants = reply.status === 'fulfilled' && Array.isArray(reply.value?.grants) ? reply.value.grants : null;
      return { project, grants, more: Boolean(grants) && partial(reply.value, grants.length, PAGE) };
    });
    if (columns.every(column => !column.grants)) {
      $('mcp-grants').replaceChildren(muted('Could not read grants. Refresh to retry.'));
      throw replies.find(reply => reply.status === 'rejected')?.reason ?? new Error('The control plane did not return MCP grants.');
    }
    matrix = { connection, projects, columns };
    const select = $('mcp-grant-project'); select.replaceChildren(...projects.map(project => { const option = element('option', upstream(project.name ?? project.id)); option.value = project.id; return option; }));
    select.value = projects.some(project => project.id === chosen) ? chosen : read.project.id;
    renderGrants(columns, all.length > projects.length || all.length >= 100);
  }

  function renderGrants(columns, truncated) {
    fence.reset('grants');
    const agents = [...new Set(columns.flatMap(column => (column.grants ?? []).map(grant => shown(grant.agent_principal_id))))].sort();
    const heading = text => { const cell = element('th', text); cell.setAttribute('scope', 'col'); return cell; };
    const node = element('table', undefined, 'data-table'); const head = element('thead'); const top = element('tr'); const body = element('tbody');
    top.append(heading('Agent'), ...columns.map(column => heading(upstream(column.project.name ?? column.project.id)))); head.append(top);
    for (const agent of agents) {
      const line = element('tr'); const name = element('th', upstream(agent)); name.setAttribute('scope', 'row'); line.append(name);
      for (const column of columns) {
        const cell = element('td');
        if (!column.grants) cell.append(muted('unavailable'));
        for (const grant of (column.grants ?? []).filter(item => shown(item.agent_principal_id) === agent)) cell.append(renderGrant(column.project, grant));
        if (!cell.children.length) cell.append(muted('none'));
        line.append(cell);
      }
      body.append(line);
    }
    node.append(element('caption', 'Active grants, agents by projects'), head, body);
    const wrap = element('div', undefined, 'table-scroll'); wrap.append(node);
    $('mcp-grants').replaceChildren(...(agents.length ? [wrap] : [muted('No agent may use this connection in the projects read.')]));
    const failed = columns.filter(column => !column.grants).map(column => upstream(column.project.name ?? column.project.id));
    if (failed.length) $('mcp-grants').append(muted(`Grants could not be read for: ${failed.join(', ')}.`));
    if (truncated) $('mcp-grants').append(muted(`Only ${columns.length} projects are shown. Select another project to see it here.`));
    if (columns.some(column => column.more)) $('mcp-grants').append(muted('Some projects have more grants than are shown.'));
  }

  function renderGrant(project, grant) {
    const tools = Array.isArray(grant.tool_names) ? grant.tool_names.map(upstream).join(', ') : `class ${upstream(grant.tool_class)}`;
    const box = element('div');
    box.append(element('p', `${tools} · up to ${upstream(grant.max_effect_class)}${grant.allow_unattended ? ' · unattended' : ''} · ${upstream(grant.max_calls_per_day)} a day · ${grant.expired ? 'expired' : 'until'} ${upstream(grant.expires_at)}`),
      act('grants', 'Revoke grant', async () => openAction({ title: 'Revoke grant', submit: 'Revoke grant', effect: `${upstream(grant.agent_principal_id)} loses this access in ${upstream(project.name ?? project.id)}. Calls that already ran are not undone.`,
        run: async (request, reason) => {
          await send(request, 'revokeProjectMcpGrant', [project.id, grant.grant_id], { reason });
          // The same terms are a new request from now on, not a repeat of the one that made this grant.
          // Requests for any other grant stay unanswered.
          for (const [terms, sent] of unanswered) if (madeBy(grant, project.id, sent)) unanswered.delete(terms);
          await recorded(request, 'Grant revoked.', () => openGrants(matrix.connection));
        } })));
    return box;
  }

  function clearReview() { reviewed = null; $('mcp-grant-review').hidden = true; $('mcp-grant-summary').replaceChildren(); }
  function reviewGrant() {
    clearReview();
    if (!matrix) throw new Error('Choose a connection first.');
    const { connection } = matrix; const blocked = grantBlock(connection);
    if (blocked) throw new Error(`${blocked} Nothing was sent.`);
    const project = matrix.projects.find(item => item.id === $('mcp-grant-project').value);
    if (!project) throw new Error('Choose a project.');
    const personal = connection.principal_kind === 'user_delegated'; const days = Number($('mcp-grant-days').value);
    if (!Number.isSafeInteger(days) || days < 1 || days > (personal ? PERSONAL_GRANT_DAYS : 365)) throw new Error(`Expiry must be 1 to ${personal ? PERSONAL_GRANT_DAYS : 365} days.`);
    const byClass = $('mcp-grant-selector').value === 'class'; const picked = grantTools.filter(item => item.input.checked).map(item => item.tool);
    if (!byClass && !picked.length) throw new Error('Choose at least one tool, or grant by tool class.');
    if (!byClass && picked.length > MAX_GRANT_TOOLS) throw new Error(`Choose at most ${MAX_GRANT_TOOLS} tools.`);
    // Tool names are sorted, because their order is part of the request and may differ after a refresh.
    const body = { agent_principal_id: $('mcp-grant-agent').value.trim(), connection_id: connection.connection_id,
      ...(byClass ? { tool_class: $('mcp-grant-class').value } : { tool_names: picked.map(tool => tool.exposed_name).sort() }),
      max_effect_class: $('mcp-grant-effect').value, allow_unattended: $('mcp-grant-unattended').checked,
      max_calls_per_day: Number($('mcp-grant-calls').value) };
    if (!body.agent_principal_id) throw new Error('Enter the agent principal ID.');
    if (byClass && !EFFECTS.includes(body.tool_class)) throw new Error('Choose a tool class.');
    if (!Object.hasOwn(EFFECT_TEXT, body.max_effect_class)) throw new Error('Choose the most this grant may do.');
    if (!Number.isSafeInteger(body.max_calls_per_day) || body.max_calls_per_day < 1 || body.max_calls_per_day > 100000) throw new Error('Enter 1 to 100000 calls a day.');
    if (personal && body.max_effect_class === 'destructive_or_financial') throw new Error('Irreversible or paid actions are not available through a personal connection.');
    if (body.allow_unattended && body.max_effect_class !== 'read_only') throw new Error('Unattended use is limited to read-only grants.');
    const terms = JSON.stringify([project.id, body, days]); const sent = unanswered.get(terms);
    const repeated = Boolean(sent) && Date.parse(sent.body.expires_at) > Date.now();
    body.expires_at = repeated ? sent.body.expires_at : new Date(Date.now() + days * 86400000).toISOString();
    reviewed = { ...reads.begin('grant'), body, projectId: project.id, connection, terms };
    const lines = grantSummary(body, { connection, connectorName: connectorName(connection.connector_id), projectName: project.name ?? project.id });
    const above = effect => EFFECTS.indexOf(effect) > EFFECTS.indexOf(body.max_effect_class);
    const over = byClass ? (above(body.tool_class) ? [`the class ${body.tool_class}`] : []) : picked.filter(tool => above(tool.effect_class)).map(tool => upstream(tool.exposed_name));
    if (over.length) lines.push(`Above the most this grant may do, so calls will be refused: ${over.join(', ')}.`);
    const off = byClass ? [] : picked.filter(tool => tool.quarantined || !tool.enabled).map(tool => upstream(tool.exposed_name));
    if (off.length) lines.push(`Disabled or quarantined, so not usable now: ${off.join(', ')}.`);
    if (repeated) lines.push('An earlier request with these terms was not confirmed. This repeats that request, with the same expiry.');
    $('mcp-grant-summary').replaceChildren(...lines.map(line => element('p', line))); $('mcp-grant-review').hidden = false; fence.apply();
  }
  async function createGrant() {
    const request = reviewed;
    if (!request?.live()) throw new Error('Review the grant again before creating it.');
    const blocked = grantBlock(request.connection);
    if (blocked) throw new Error(`${blocked} Nothing was sent.`);
    const repeats = unanswered.get(request.terms)?.body.expires_at === request.body.expires_at;
    unanswered.set(request.terms, { projectId: request.projectId, body: request.body });
    let made;
    try { made = await send(request, 'createProjectMcpGrant', [request.projectId], request.body); } catch (error) {
      // A refusal settles only the attempt it answers. An earlier one without an answer may still have
      // been recorded, or be on its way, so its request is kept.
      if (!repeats && REFUSED.test(error.message)) unanswered.delete(request.terms);
      throw error;
    }
    if (!request.live()) return;
    unanswered.delete(request.terms);
    clearReview(); $('mcp-grant-form').reset(); for (const item of grantTools) item.input.checked = false;
    await recorded(request, 'Grant created.', () => openGrants(request.connection));
    // A repeated request is answered with the first reply, even if that grant has ended since.
    const column = matrix?.columns?.find(item => item.project.id === request.projectId);
    if (current(request) && made?.grant_id && column?.grants && !column.more && !column.grants.some(grant => grant.grant_id === made.grant_id)) {
      notice('This request was recorded, but its grant is no longer active. Review the terms again to create a new one.');
    }
  }

  async function loadCalls(fresh = true) {
    leaveReader(); permit('listProjectMcpCalls'); pageReader ??= reader();
    const read = reads.begin('calls');
    if (fresh || !audit) {
      const value = id => $(id).value.trim() || null;
      audit = { rows: [], filters: { agentId: value('mcp-calls-agent'), personId: value('mcp-calls-person'), connectorId: value('mcp-calls-connector'), outcome: value('mcp-calls-outcome') } };
      $('mcp-calls').replaceChildren(); $('mcp-calls-more').hidden = true;
    }
    const state = audit;
    const response = await ask('listProjectMcpCalls', read.connectionId, read.project.id, { ...state.filters, offset: state.rows.length, limit: CALL_PAGE });
    // Another person may have taken over the page while the reply was on its way.
    if (leaveReader() || !read.live()) return;
    const page = rows(response, 'calls'); state.rows.push(...page);
    $('mcp-calls-more').hidden = !page.length || !partial(response, page.length, CALL_PAGE);
    $('mcp-calls').replaceChildren(state.rows.length ? table(element, 'Tool calls and refusals', ['Started', 'Agent', 'Connector', 'Tool', 'Effect', 'Permissions used', 'On behalf of', 'Outcome'],
      state.rows.map(call => [call.started_at, call.acting_agent_id, connectorName(call.connector_id), call.tool_name, call.effect_class].map(upstream)
        .concat(principalBadge(call), call.on_behalf_of_principal_id ? upstream(call.on_behalf_of_principal_id) : 'nobody',
          upstream(call.outcome) + (call.refusal_code ? ` (${upstream(call.refusal_code)})` : '')))) : muted('No recorded call matches.'));
  }

  // -- Overview: read-only, and composed of the same reads as the rest of this page. ---------------
  function clearPosture(status = '') {
    posture = null; postureChanged = false; $('mcp-posture').replaceChildren(); $('mcp-posture-status').textContent = status;
  }
  function clearOverview() {
    clearPosture();
    overview = overviewScope = null; overviewChanged = overviewRead = false; listed.connectors = listed.connections = null; clearedAt = ++clock;
    $('mcp-overview').replaceChildren(); $('mcp-overview-status').textContent = '';
    showAttention();
  }

  // -- The "Needs attention" filter. It sends nothing; it only shows less of what was read. ---------
  function connectionsOld() { if (linkPart) linkPart = { ...linkPart, old: true }; showAttention(); }
  /** Forgets what was read for another project or connection, and the filter with it. */
  function clearAttention(keepFilter = false) {
    linkPart = null; linkCards = []; attentionOnly &&= keepFilter; showAttention();
  }
  /** Cards are hidden, not drawn again, so that a command that is running keeps its button. */
  function showAttention() {
    for (const { card, need } of linkCards) card.hidden = attentionOnly && !need;
    for (const [id, pressed] of [['mcp-attention-all', !attentionOnly], ['mcp-connections-all', !attentionOnly], ['mcp-attention-only', attentionOnly], ['mcp-connections-attention', attentionOnly]]) $(id).setAttribute('aria-pressed', String(pressed));
    const say = (id, text) => { if ($(id).textContent !== text) $(id).textContent = text; };
    // Before the first read has ended there is nothing to count, and nothing that failed.
    const found = overviewRead ? summarizeAttention({ connectors: overview?.connectors, connections: linkPart, agents: overview?.agents, unknownCalls: overview?.unknownCalls, empty: overview?.empty, changed: overviewChanged, ownerOnly: !isRootOwner() }) : null;
    say('mcp-attention-only', found ? attentionLabel(found) : 'Needs attention'); say('mcp-attention-status', found ? attentionText(found) : '');
    const known = linkPart || overviewRead; const gaps = connectionGaps(linkPart); const count = linkPart?.value.items.length ?? 0;
    say('mcp-connections-attention', known ? attentionLabel({ count, known: Boolean(linkPart), gaps }) : 'Needs attention');
    say('mcp-connections-shown', !known || !attentionOnly ? '' : [linkPart && `Showing ${count} of ${linkCards.length} connection(s): only those that need attention.`, ...gaps,
      'Choose Show everything to see the rest.'].filter(Boolean).join(' '));
    if (attentionOnly && overview) renderOverview();
  }
  function filterAttention(only) {
    leaveReader();
    if (overviewScope && !current(overviewScope)) return;
    if (attentionOnly === only) return;
    attentionOnly = only; showAttention();
    if (!only && overview) renderOverview();
  }
  function attentionNodes(unread) {
    if (!linkPart) return [unread('the connections')];
    const { items } = linkPart.value; const gaps = connectionGaps(linkPart);
    return [...(linkPart.old ? [element('p', `Could not be refreshed. Read at ${linkPart.readAt}; it may be out of date.`, 'warning')] : []),
      items.length ? table(element, 'Connections that need attention', ['Account', 'Connector', 'State'], items.map(item => [upstream(item.label ?? item.connectionId), upstream(connectorName(item.connectorId)), item.need]))
        : muted(gaps.length ? 'None was found among the connections that were read.' : 'No connection needs attention.'),
      ...gaps.map(muted), ...(items.length ? [muted('Sign in again or confirm the account under Connections below. Another person may have to finish their own sign-in.')] : [])];
  }

  function overviewStatus() {
    $('mcp-overview-status').textContent = [
      overview.old && 'Some parts could not be refreshed. They show what was read earlier and may be out of date. Choose Refresh overview to try again.',
      overview.missing && 'Some parts could not be read. Choose Refresh overview to try again.',
      overviewChanged && 'Something was changed on this page, or may have been, while this overview was read or after it. Choose Refresh overview to count it.',
      !overview.old && !overview.missing && !overviewChanged && `Read at ${overview.connectors.readAt}.`].filter(Boolean).join(' ');
  }
  /** A few at a time, so that one page does not send dozens of requests at once. */
  async function inTurn(items, read, work) {
    const done = [];
    for (let start = 0; start < items.length && read.live(); start += 5) done.push(...await Promise.all(items.slice(start, start + 5).map(work)));
    return done;
  }

  /** `pass`: when this load of the page began. A list whose read began before it is shown as old.
   * `seen`: the changes counted by then. */
  async function loadOverview(pass, seen) {
    if (leaveReader()) return;
    // Set again: a refusal of an earlier load may have cleared it since this load began.
    const read = overviewScope = reads.begin('overview'); const fresh = {}; const lists = {}; let refused = null; let failure = null;
    // `own`: any refusal clears the overview. Another project or one connector may just be gone or not
    // open to this identity (403 or 404), so that is only noted; a refused credential (401) still clears.
    const failed = (error, own = true) => {
      const status = refusedStatus(error); failure ??= error;
      if (status && (own || status === 401)) refused ??= error;
      return null;
    };
    const attempt = (work, own) => Promise.resolve().then(work).catch(error => failed(error, own));
    const { connectors: directory, connections } = listed; const project = read.project;
    if (directory?.list) fresh.connectors = summarizeConnectors(directory.list);
    if (connections?.list) fresh.connections = summarizeConnections(connections.list, connections.more);
    for (const [name, part] of Object.entries({ connectors: directory, connections })) {
      if (part?.list) lists[name] = { readAt: part.readAt, old: Boolean(part.error) || part.listBegan < pass };
      // An error from before this load is not a failure of this load.
      if (part?.error ? part.began > pass : !part?.list) failed(part?.error ?? new Error(`The ${name} were not read.`));
    }

    // The control plane refuses the call audit to everyone but the root owner, and that 403 would end the
    // session, so it is not requested for anyone else.
    const ownerOnly = !isRootOwner();
    // The section below the overview. Its own refusal clears only that section, but a refused
    // credential (401) clears both, like a refusal of the overview.
    const scoped = {}; let scopedRefusal = null;
    const attemptScoped = work => Promise.resolve().then(work).catch(error => {
      const status = refusedStatus(error); failure ??= error;
      if (status) scopedRefusal ??= error;
      if (status === 401) refused ??= error;
    });
    // The grants of this project count in both places and are read once.
    let projectGrants = null;
    const readProjectGrants = () => (projectGrants ??= ask('listProjectMcpGrants', read.connectionId, project.id, { status: 'active', offset: 0, limit: POSTURE_GRANTS }));
    const readPosture = () => Promise.all([
      attemptScoped(async () => { scoped.scope = summarizeScope(await readProjectGrants(), connections?.list ? connections : null); }),
      attemptScoped(async () => { scoped.approvals = summarizeApprovals(await ask('listProjectAgentToolApprovals', read.connectionId, project.id, { status: 'pending', offset: 0, limit: POSTURE_APPROVALS })); }),
      !ownerOnly && attemptScoped(async () => { scoped.activity = summarizeActivity(await ask('listProjectMcpCalls', read.connectionId, project.id, { offset: 0, limit: POSTURE_CALLS })); })]);

    const readTools = async () => {
      const wanted = fresh.connectors.readable; const some = wanted.slice(0, HUB_CONNECTORS);
      const details = await inTurn(some, read, id => attempt(async () => {
        const detail = await ask('getMcpConnector', read.connectionId, id);
        return detail?.connector_id === id ? detail : null;
      }, false));
      const found = summarizeTools(details, wanted.length - some.length);
      if (!some.length || found.connectors) fresh.tools = found;
    };
    const readGrants = async () => {
      // Without a connection there is nothing that a grant could use. An old list does not show that.
      if (!connections.list.length && !lists.connections.old) { fresh.grants = summarizeGrants([], []); return; }
      const all = await attempt(async () => rows(await ask('projects', read.connectionId, { offset: 0, limit: 100 }), 'projects'));
      const others = (all ?? []).filter(item => isRecord(item) && typeof item.id === 'string' && item.id !== project.id);
      const projects = [project, ...others].slice(0, GRANT_PROJECTS);
      const columns = await inTurn(projects, read, item => attempt(async () => {
        const response = await (item === project ? readProjectGrants() : ask('listProjectMcpGrants', read.connectionId, item.id, { status: 'active', offset: 0, limit: PAGE })); const grants = rows(response, 'grants');
        return { grants, more: partial(response, grants.length, PAGE) };
      }, item.id === project.id));
      const found = summarizeGrants(columns, connections.list, { moreProjects: !all || all.length >= 100 || others.length + 1 > projects.length });
      if (found.projects) fresh.grants = found;
    };
    const readCalls = async () => {
      const found = []; let more = true;
      for (let page = 0; page < HUB_CALL_PAGES && more && read.live() && isRootOwner(); page++) {
        const response = await ask('listProjectMcpCalls', read.connectionId, project.id, { outcome: 'outcome_unknown', offset: page * CALL_PAGE, limit: CALL_PAGE });
        const calls = rows(response, 'calls'); found.push(...calls);
        more = calls.length > 0 && partial(response, calls.length, CALL_PAGE);
      }
      fresh.unknownCalls = summarizeCalls(found, more);
    };
    // Runs and calls depend only on the project. Which tools to read depends on a current directory.
    const empty = fresh.connectors?.total === 0 && fresh.connections?.total === 0;
    if (!refused && !empty) {
      await Promise.all([fresh.connectors && !lists.connectors.old && attempt(readTools), fresh.connections && attempt(readGrants),
        attempt(async () => { fresh.agents = summarizeAgents(rows(await ask('hostedAgents', read.connectionId, project.id), 'agents')); }), !ownerOnly && attempt(readCalls), readPosture()]);
    }
    leaveReader(); if (!read.live()) return;
    if (refused) {
      clearOverview();
      $('mcp-overview-status').textContent = `The control plane refused a read for this overview, so nothing is shown. ${upstream(refused.message)}`;
      $('mcp-posture-status').textContent = `${POSTURE_TEXT.refused} ${upstream(refused.message)}`;
      overviewRead = true; showAttention();
    } else {
      overview = mergeOverview(overview, fresh, new Date().toISOString(), lists, ownerOnly);
      // Only a complete refresh is sure to count an earlier change.
      overviewChanged = changes !== seen || (overviewChanged && (overview.old || overview.missing));
      overviewRead = true; overviewStatus(); showAttention();
      if (!attentionOnly) renderOverview();
      if (scopedRefusal) clearPosture(`${POSTURE_TEXT.refused} ${upstream(scopedRefusal.message)}`);
      else {
        posture = mergePosture(posture, scoped, new Date().toISOString(), { links: lists.connections ?? null, ownerOnly, empty, listsOld: overview.old });
        postureChanged = changes !== seen || (postureChanged && (posture.old || posture.missing));
        showPostureStatus(); renderPosture();
      }
    }
    // The parts above explain a failed read. A lost connection still has to reach the shell.
    if (failure && await api.status().catch(() => undefined) === null) throw refused ?? failure;
  }

  // -- Scope posture & recent activity: counts only. The "Needs attention" filter leaves it as it is. --
  function showPostureStatus() { $('mcp-posture-status').textContent = postureStatus(posture, postureChanged); }
  function renderPosture() {
    if (posture.empty) { $('mcp-posture').replaceChildren(muted(POSTURE_TEXT.empty)); return; }
    const warning = text => element('p', text, 'warning');
    const card = (title, part, what, lines, more = () => []) => {
      const node = element('article', undefined, 'card'); node.append(element('h4', title));
      if (!part) { node.append(warning(`Could not read ${what}. This does not mean that there are none.`)); return node; }
      if (part.old) node.append(warning(`Could not be refreshed. Read at ${part.readAt}; it may be out of date.`));
      const { rows: fields, notes } = lines(part.value);
      node.append(recordFields(fields), ...more(part.value), ...notes.map(muted)); return node;
    };
    const activity = posture.ownerOnly ? element('article', undefined, 'card') : card('Recent external tool calls', posture.activity, 'the call audit', activityView);
    if (posture.ownerOnly) activity.append(element('h4', 'Recent external tool calls'), muted(POSTURE_TEXT.ownerOnly));
    $('mcp-posture').replaceChildren(
      card('Scope of active grants', posture.scope, 'the grants', scopeView, found => [
        ...(posture.links?.old ? [warning(`The connection states were read at ${posture.links.readAt} and may be out of date.`)] : []),
        ...(found.connectors.length ? [disclosure('Active grants by connector', table(element, 'Active grants by connector', ['Connector ID', 'Active grants'],
          found.connectors.map(row => [upstream(row.connectorId), countText(row.active, found.partial)])))] : [])]),
      card('Pending tool approvals', posture.approvals, 'the pending tool approvals', approvalsView), activity);
  }

  function renderOverview() {
    // A connection may have been registered since the hub was read as empty.
    const added = overview.empty && attentionOnly && linkPart?.value.total > 0;
    if (overview.empty && !added) { $('mcp-overview').replaceChildren(muted(HUB_TEXT.empty)); return; }
    // `names` tells the parts of one card apart when only some of them are old.
    const card = (title, parts, draw, names = []) => {
      const node = element('article', undefined, 'card'); node.append(element('h4', title));
      for (const [index, part] of parts.entries()) if (part?.old) node.append(element('p', `${names[index] ? `${names[index]}: ` : ''}Could not be refreshed. Read at ${part.readAt}; it may be out of date.`, 'warning'));
      node.append(...draw(...parts.map(part => part?.value))); return node;
    };
    const unread = what => element('p', `Could not read ${what}. This does not mean that there are none.`, 'warning');
    const notes = lines => lines.map(muted);
    const { connectors: directory, connections, tools: toolPart, grants, agents, unknownCalls } = overview; const ownerOnly = !isRootOwner();
    const attention = card('Needs your attention in this project', [agents, unknownCalls], (hosted, unknown) => [
      ...waitingNodes(hosted, unread), ...(ownerOnly ? [element('p', 'Calls with an unknown outcome'), muted(HUB_TEXT.ownerOnly)] : callNodes('Calls with an unknown outcome', unknown, HUB_TEXT.unknown, unread)), muted(HUB_TEXT.tainted)], ['Hosted agents', 'Call audit']);
    if (attentionOnly) {
      $('mcp-overview').replaceChildren(card('Connections that need attention', [], () => attentionNodes(unread)), ...(added ? [HUB_TEXT.added, ...(ownerOnly ? [HUB_TEXT.ownerOnly] : [])].map(muted) : [attention]));
      return;
    }
    $('mcp-overview').replaceChildren(
      card('Connections', [connections, directory], (links, hub) => [
        ...(links ? [recordFields([['Registered', countText(links.total, links.partial)], ['Confirmed and active', links.active], ['Not finished or not yet confirmed', links.pending],
          ['Needs sign-in again', links.reauth], ['Revoked', links.revoked], ['Unrecognized records', links.malformed]])] : [unread('the connections')]),
        ...(links?.partial ? [muted('There are more connections than were read. The counts cover the newest ones.')] : []),
        ...(links?.pending ? [muted('A connection that is not finished or not yet confirmed gives no access. Its sign-in may still be open, with nothing to confirm yet, or it may be for another person to finish.')] : []),
        ...(links?.toConfirm ? [element('p', `${countText(links.toConfirm, links.partial)} with a finished sign-in waiting for your confirmation. Check the account below before you confirm it.`)] : []),
        ...(links?.stopped ? [element('p', `Access has stopped for ${countText(links.stopped, links.partial)} of these until you confirm the account.`, 'warning')] : []),
        ...(links?.malformed ? [muted('An unrecognized record has no usable ID or a state that this version does not know. Do not rely on it.')] : []),
        ...(hub ? [recordFields([['Connectors registered', hub.total], ['Connectors active', hub.active], ['Connectors degraded', hub.degraded], ['Connectors quarantined', hub.quarantined],
          ['Connectors in draft', hub.draft], ['Connectors revoked', hub.revoked], ['Connectors whose last test failed', hub.failedTest], ['Unrecognized connector records', hub.malformed + hub.other]]),
        ...(hub.draft || hub.degraded || hub.quarantined || hub.failedTest ? [muted(HUB_TEXT.health)] : [])] : [unread('the connectors')])], ['Connections', 'Connectors']),
      card('Tool review', [toolPart], found => (found ? [
        recordFields([['Reviewed', countText(found.reviewed, found.partial)], ['Not reviewed', countText(found.unreviewed, found.partial)], ['Quarantined', countText(found.quarantined, found.partial)]]),
        muted('Reviewed means that the owner saved a policy for the tool. Agents cannot use a tool without one. A quarantined tool changed on the server and stays unavailable until its new snapshot is approved.'),
        ...notes(toolGaps(found))] : [unread('the tools')])),
      card('Agent access', [grants], found => (found ? [
        recordFields([['Active grants', countText(found.active, found.partial)], ['Past their expiry, not revoked', countText(found.expired, found.partial)], ['Projects read', found.projects]]),
        ...(found.connections.length ? [disclosure('Active grants by connection', table(element, 'Active grants by connection', ['Account', 'Connector', 'Connection state', 'Active grants', 'Past their expiry'],
          found.connections.map(row => [upstream(row.label ?? row.connectionId), upstream(connectorName(row.connectorId)), connectionStateText(row),
            countText(row.active, found.partial), countText(row.expired, found.partial)]))), muted(HUB_TEXT.usable)] : []),
        ...(connections?.old && !grants.old ? [element('p', `The connection states were read at ${connections.readAt} and may be out of date.`, 'warning')] : []),
        ...notes(grantGaps(found))] : [unread('the grants')])),
      attention,
    );
  }
  function waitingNodes(found, unread) {
    if (!found) return [unread('the hosted agents')];
    const nodes = [element('p', `Runs waiting for an unknown outcome: ${countText(found.waitingRuns, found.partial)}`)];
    if (found.partial) nodes.push(muted(`Only the first ${HUB_AGENTS} agents can be read here. Runs of other agents may wait too.`));
    if (found.waiting.length) nodes.push(muted(HUB_TEXT.waiting), ...found.waiting.map(item => element('p',
      `${upstream(item.agent)}: ${item.count} run(s)${item.runs.length ? ` (${item.runs.map(upstream).join(', ')})` : ''}${item.since ? `, since ${upstream(item.since)}` : ''}`)));
    if (found.unclear.length) nodes.push(element('p', `Agents with a wait that was not explained: ${found.unclear.map(upstream).join(', ')}`), muted(HUB_TEXT.unclear));
    if (found.stale) nodes.push(muted(`${found.stale} of ${found.agents} agent(s): ${HUB_TEXT.stale}`));
    if (found.malformed) nodes.push(muted(`${found.malformed} agent record(s) could not be recognized and are not counted.`));
    return nodes;
  }
  function callNodes(title, found, text, unread) {
    if (!found) return [unread(`the call audit (${title.toLowerCase()})`)];
    const nodes = [element('p', `${title}: ${countText(found.count, found.partial)}`)];
    if (found.count) nodes.push(muted(text), disclosure(`Newest ${found.items.length}`, table(element, title, ['Started', 'Agent', 'Connector', 'Tool', 'Run', 'Call'],
      found.items.map(item => [item.startedAt, item.agent, item.connectorName ?? connectorName(item.connectorId), item.tool, item.run, item.callId].map(upstream)))));
    if (found.partial) nodes.push(muted('Only the newest records of the call audit were read. Older ones are in the call audit below.'));
    if (found.malformed) nodes.push(muted(`${found.malformed} audit record(s) could not be recognized and are not counted.`));
    return nodes;
  }

  /** The connections are read once, for their table and for the overview. `alwaysConnections`: read them
   * even when the directory could not be read. Their cards then name connectors as last read. */
  async function loadPage(connectorId = null, { alwaysConnections = false } = {}) {
    leaveReader(); const started = reads.begin('page'); const pass = ++clock; const seen = changes;
    // Never keep, or mark as old, what was read for another project.
    if (overviewScope && !current(overviewScope)) { clearOverview(); links = []; fence.reset('connections'); $('mcp-connections').replaceChildren(); clearAttention(); }
    overviewScope = started; pageReader = reader();
    $('mcp-overview-status').textContent = overview ? 'Refreshing. What is shown was read earlier.' : 'Reading connector health…';
    $('mcp-posture-status').textContent = posture ? POSTURE_TEXT.refreshing : POSTURE_TEXT.reading;
    // Connections name their connector and its sign-in method, so the directory comes first.
    let unread = null;
    try { await loadDirectory(); } catch (error) {
      if (!alwaysConnections) {
        if (started.live()) { connectionsOld(); await loadOverview(pass, seen); }
        throw error;
      }
      unread = error;
    }
    if (!current(started)) return;
    // A later load has taken over. It reads the lists again, but not the connector this one was to open.
    if (!started.live()) { if (connectorId && connectorId === selected) await open(connectorId); return; }
    const results = await Promise.allSettled([refreshConnections(), ...(connectorId ? [open(connectorId)] : [])]);
    if (!current(started)) return;
    if (started.live()) await loadOverview(pass, seen);
    const failed = results.find(result => result.status === 'rejected')?.reason ?? unread;
    if (failed && current(started)) throw failed;
  }

  // Without options the connection itself ended, and its command keys with it.
  function clear(options) {
    if (!options) unanswered.clear();
    pageReader = null;
    clearOverview(); clearAttention(options?.keepSelection === true);
    reads.cancel(); connectors = []; links = []; grantTools = []; selected = action = matrix = audit = null; clearReview();
    for (const group of ['connector', 'connections', 'grants']) fence.reset(group);
    for (const id of ['mcp-directory', 'mcp-connector-detail', 'mcp-test-result', 'mcp-tools', 'mcp-snapshots', 'mcp-connections', 'mcp-grants', 'mcp-grant-tools', 'mcp-calls', 'mcp-connection-connector']) $(id).replaceChildren();
    for (const id of ['mcp-register-form', 'mcp-connection-form', 'mcp-action-form', 'mcp-grant-form', 'mcp-calls-form']) $(id).reset();
    showSealedFields();
    for (const id of ['mcp-connector-panel', 'mcp-grants-panel', 'mcp-calls-more']) $(id).hidden = true;
    $('mcp-oauth-status').textContent = ''; $('mcp-action-dialog').close();
  }
  /** Clears the page when another person, or the same one in another role, now uses it: what was read for
   * the root owner must not stay for an enrolled person. Returns whether it did. Also shows the call
   * audit's form to the root owner only, and the reason to anyone else. */
  function leaveReader() {
    $('mcp-calls-form').hidden = !isRootOwner(); $('mcp-calls-owner-only').hidden = isRootOwner();
    if (pageReader === null || pageReader === reader()) return false;
    clear(); pageReader = reader(); return true;
  }

  for (const id of ['mcp-register-submit', 'mcp-connection-submit', 'mcp-action-submit', 'mcp-grant-create']) fence.add('panel', $(id));
  const onSubmit = (form, button, work) => $(form).addEventListener('submit', event => {
    event.preventDefault(); guarded(() => (button ? fence.run($(button), work) : work()));
  });
  onSubmit('mcp-register-form', 'mcp-register-submit', register);
  onSubmit('mcp-connection-form', 'mcp-connection-submit', registerConnection);
  $('mcp-connection-connector').addEventListener('change', showSealedFields);
  onSubmit('mcp-action-form', 'mcp-action-submit', submitAction);
  onSubmit('mcp-grant-form', null, async () => reviewGrant());
  onSubmit('mcp-calls-form', null, () => loadCalls());
  // Editing the form after a review would otherwise create something other than what was read.
  $('mcp-grant-form').addEventListener('input', clearReview);
  $('mcp-grant-selector').addEventListener('change', showGrantSelector);
  $('mcp-grant-create').addEventListener('click', () => guarded(() => fence.run($('mcp-grant-create'), createGrant)));
  $('mcp-calls-more').addEventListener('click', () => guarded(() => loadCalls(false)));
  const onRefresh = (button, options) => $(button).addEventListener('click', () => guarded(async () => {
    if (!isOwner()) throw new Error('MCP connectors need the owner credential or an enrolled person. Nothing was sent.');
    await loadPage(null, options);
  }));
  for (const [id, only] of [['mcp-attention-all', false], ['mcp-connections-all', false], ['mcp-attention-only', true], ['mcp-connections-attention', true]]) $(id).addEventListener('click', () => filterAttention(only));
  onRefresh('mcp-overview-refresh');
  // The overview follows, so that it counts the same connections as the table shows.
  onRefresh('mcp-connections-refresh', { alwaysConnections: true });

  return {
    async load() {
      leaveReader();
      $('mcp-owner-only').hidden = isOwner(); $('mcp-content').hidden = !isOwner();
      $('mcp-connection-editor').hidden = !isRootOwner(); $('mcp-connection-root-only').hidden = isRootOwner();
      if (!isOwner()) { clearOverview(); return; }
      await loadPage(selected);
    },
    clear,
    availability() { leaveReader(); fence.apply(); },
  };
}

/** Why this person cannot approve a request here, or null. Denying needs only the exact call. */
export function approvalBlock(approval, principalId, now = Date.now()) {
  const expires = Date.parse(approval?.expires_at);
  if (!Number.isFinite(expires) || expires <= now) return 'This request has expired. An expired request is denied.';
  if (approval.required_approver_id && approval.required_approver_id !== principalId) return `Only ${upstream(approval.required_approver_id)} may decide this, because the call would act as that person.`;
  if (!isDigest(approval.args_sha256)) return 'The exact call has no recorded digest, so it cannot be decided here.';
  if (approval.args_preview === undefined || approval.args_preview === null) return 'The arguments were not returned, so there is nothing to approve.';
  return null;
}

export function createMcpApprovalsView(tools) {
  const { api, $, element, recordFields, notice, current, identity } = tools;
  const { isOwner, fence, reads, ask, send, act, muted } = createTools(tools);

  function render(approval) {
    const card = element('article', undefined, 'card'); const principalId = identity()?.principalId;
    const taint = Array.isArray(approval.taint_labels) ? approval.taint_labels.map(upstream).join(', ') || 'none' : 'not recorded';
    card.append(element('span', upstream(approval.effect_class), 'tag'), element('h3', upstream(approval.exposed_name)),
      recordFields([['Connector', upstream(approval.connector_name ?? approval.connector_id)], ['Agent', upstream(approval.agent_principal_id)], ['Acts as', principalBadge(approval)],
        ['Untrusted or private sources in this run', taint], ['Call digest', upstream(approval.args_sha256)], ['Expires', upstream(approval.expires_at)]]),
      element('h4', 'Arguments (redacted)'), element('pre', upstreamJson(approval.args_preview)));
    const blocked = approvalBlock(approval, principalId);
    if (blocked) card.append(muted(blocked));
    const mayDecide = isDigest(approval.args_sha256) && (!approval.required_approver_id || approval.required_approver_id === principalId);
    if (!blocked) card.append(act('approvals', 'Approve this exact call', () => decide(approval, 'approve')));
    if (mayDecide) card.append(act('approvals', 'Deny', () => decide(approval, 'deny')));
    return card;
  }

  async function decide(approval, decision) {
    const read = reads.begin('decide'); const blocked = decision === 'approve' && approvalBlock(approval, identity()?.principalId);
    if (blocked) throw new Error(blocked);
    await send(read, 'decideProjectAgentToolApproval', [read.project.id, approval.approval_id], { decision, expected_args_sha256: approval.args_sha256 });
    if (!current(read)) return;
    notice(decision === 'approve' ? 'Approved for one use. This does not show that the call ran.' : 'Denied.');
    await load();
  }

  async function load() {
    if (!isOwner()) { $('mcp-approvals').replaceChildren(); return; }
    const read = reads.begin('approvals'); let response; let approvals;
    try {
      response = await ask('listProjectAgentToolApprovals', read.connectionId, read.project.id, { status: 'pending', offset: 0, limit: PAGE });
      approvals = rows(response, 'approvals');
    } catch (error) {
      if (!read.live()) return;
      // A control plane without this route must not take the rest of Hosted agents down with
      // it, but a lost connection still has to surface.
      fence.reset('approvals'); $('mcp-approvals').replaceChildren(muted(`Could not read pending tool approvals. ${upstream(error.message)}`));
      if (await api.status() === null) throw error;
      return;
    }
    if (!read.live()) return;
    fence.reset('approvals'); $('mcp-approvals').replaceChildren(...approvals.map(render));
    if (!approvals.length) $('mcp-approvals').append(muted('No tool call is waiting for approval.'));
    if (partial(response, approvals.length, PAGE)) $('mcp-approvals').append(muted(`Only the first ${approvals.length} requests are shown.`));
  }

  return {
    load,
    clear() { reads.cancel(); fence.reset('approvals'); $('mcp-approvals').replaceChildren(); },
    availability: fence.apply,
  };
}
