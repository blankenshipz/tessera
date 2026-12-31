/** MCP connectors administration view and the pending tool approvals block in Hosted agents.
 * Server names, tool descriptions, account labels, arguments and errors come from third
 * parties. They are untrusted data and are only ever written as text.
 */
import { createFence, createReads, isDigest, isRevision, shown, table } from './view-tools.mjs';
import { visibleText } from './plan-terms.mjs';

const PAGE = 200;
const CALL_PAGE = 100;
const GRANT_PROJECTS = 25;
const PERSONAL_GRANT_DAYS = 30;
const EFFECTS = ['read_only', 'write_idempotent', 'write_external', 'destructive_or_financial'];
const EFFECT_TEXT = {
  read_only: 'read only', write_idempotent: 'make changes that are safe to repeat',
  write_external: 'make changes other people can see', destructive_or_financial: 'make irreversible, administrative or paid changes',
};
// Strictest first. `default` follows the project's involvement level.
const APPROVAL_RULES = ['always', 'default', 'relaxed'];
const CONNECTABLE = ['admitted', 'active', 'degraded'];
const SNAPSHOT_FIELDS = ['server_info', 'protocol_version', 'oauth_metadata_sha256', 'egress_policy_sha256'];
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

/** Field-level differences as [subject, field, before, after], as raw untrusted text. */
export function snapshotDiff(before, after) {
  const rows = [];
  for (const field of SNAPSHOT_FIELDS) for (const row of fieldChanges(before?.[field], after?.[field])) rows.push([`connector ${field}`, ...row]);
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

/** Shared by both views: owner-only calls, commands and buttons. */
function createTools(tools) {
  const { api, element, guarded, command, canMutate, scope, current, identity } = tools;
  const isOwner = () => isMcpOwner(identity());
  const fence = createFence(() => canMutate() && isOwner());
  const reads = createReads({ scope, current });
  // The single path to the bridge, so no handler can send an owner route for another identity.
  const ask = async (method, ...args) => {
    if (!isOwner()) throw new Error('MCP connectors need the owner credential or an enrolled person. Nothing was sent.');
    return api[method](...args);
  };
  return {
    isOwner, fence, reads, ask,
    muted: text => element('p', text, 'muted'),
    send: (request, method, args, body) => command([method, ...args].join(':'), body,
      (id, key) => ask(method, id, ...args, body, key), request.live),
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
const partial = (response, count, size) => response.next_offset != null || count >= size;

export function createMcpConnectorsView(tools) {
  const { $, element, recordFields, disclosure, guarded, notice, current, identity } = tools;
  const { isOwner, fence, reads, ask, send, act, muted } = createTools(tools);
  let connectors = []; let selected = null; let action = null; let matrix = null; let reviewed = null; let audit = null;

  const me = () => identity()?.principalId;
  const connectorName = id => connectors.find(item => item.connector_id === id)?.display_name ?? id;
  const ownPersonal = connection => connection.principal_kind === 'user_delegated' && Boolean(me()) && connection.owner_principal_id === me();
  const choices = (label, values, value) => {
    const wrap = element('label', label); const select = element('select');
    for (const option of new Set([...(value ? [value] : []), ...values])) { const node = element('option', upstream(option)); node.value = option; select.append(node); }
    select.value = value ?? values[0]; wrap.append(select);
    return { wrap, select };
  };

  // One dialog for every decision that needs a reason or an explicit confirmation.
  function openAction({ title, effect, submit, confirm = null, reason = true, run }) {
    action = { ...reads.begin('action'), confirm, reason, run };
    $('mcp-action-heading').textContent = title; $('mcp-action-effect').textContent = effect; $('mcp-action-submit').textContent = submit;
    $('mcp-action-confirm-label').hidden = !confirm; $('mcp-action-confirm-text').textContent = confirm ?? ''; $('mcp-action-confirm').checked = false;
    $('mcp-action-reason-label').hidden = !reason; $('mcp-action-reason').value = '';
    fence.apply(); $('mcp-action-dialog').showModal();
  }
  async function submitAction() {
    const request = action; const reason = $('mcp-action-reason').value.trim();
    if (!request?.live()) throw new Error('This request is no longer current. Open it again.');
    if (request.reason && !reason) throw new Error('Give a reason.');
    if (request.confirm && !$('mcp-action-confirm').checked) throw new Error('Tick the confirmation first.');
    await request.run(request, reason);
    if (!request.live()) return;
    action = null; $('mcp-action-dialog').close();
  }
  // A failed refresh must not read as a failed command, which would invite a second one.
  async function recorded(request, message, ...refreshes) {
    if (!current(request)) return;
    notice(message);
    const failed = (await Promise.allSettled(refreshes.map(refresh => refresh()))).some(result => result.status === 'rejected');
    if (failed && current(request)) notice(`${message} The page could not be refreshed; what it shows may be stale.`);
  }

  async function loadDirectory() {
    const read = reads.begin('directory');
    const response = await ask('listMcpConnectors', read.connectionId);
    if (!read.live()) return;
    connectors = rows(response, 'connectors');
    $('mcp-directory').replaceChildren(...connectors.map(connector => {
      const card = element('article', undefined, 'card');
      card.append(element('span', upstream(connector.state), 'tag'), element('h3', upstream(connector.display_name)),
        recordFields([['Source', connector.kind === 'catalog' ? 'Reviewed catalog entry' : 'Custom, registered by the owner'],
          ['Last handshake', handshakeText(connector)], ['Pinned digest', upstream(connector.admission_digest)], ['Last use', upstream(connector.last_used_at)]]));
      if (connector.state_reason) card.append(element('p', upstream(connector.state_reason)));
      card.append(act('directory', 'Open connector', () => open(connector.connector_id), false));
      return card;
    }));
    if (!connectors.length) $('mcp-directory').append(muted('No connector is registered.'));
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
        await recorded(request, 'Connector revoked.', loadDirectory, loadConnections, () => open(id));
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
    // The pin comes from the admitted connector record, never from the reply carrying the URL.
    const connector = await ask('getMcpConnector', read.connectionId, id);
    if (!read.live()) return;
    const pinned = connector?.connector_id === id ? connector.oauth_authorization_endpoint : null;
    if (typeof pinned !== 'string' || !pinned) throw new Error('This connector has no pinned authorization endpoint. Nothing was opened.');
    const flow = await send(read, 'startMcpOAuth', [id], { principal_kind, ...(connection_id ? { connection_id } : {}) });
    if (!read.live()) return;
    if (typeof flow?.authorization_url !== 'string') throw new Error('The control plane did not return a sign-in address.');
    await ask('openMcpOAuthUrl', read.connectionId, flow.authorization_url, pinned);
    if (!read.live()) return;
    $('mcp-oauth-status').textContent = 'The sign-in page was opened in your browser. Finish there, then refresh connections here and confirm the account. Nothing is connected until you confirm.';
    await loadConnections();
  }

  async function loadConnections() {
    const read = reads.begin('connections');
    const response = await ask('listMcpConnections', read.connectionId, { offset: 0, limit: PAGE });
    if (!read.live()) return;
    const connections = rows(response, 'connections');
    fence.reset('connections'); $('mcp-connections').replaceChildren(...connections.map(renderConnection));
    if (!connections.length) $('mcp-connections').append(muted('No account is connected.'));
    if (partial(response, connections.length, PAGE)) $('mcp-connections').append(muted(`Only the first ${connections.length} connections are shown.`));
  }

  function renderConnection(connection) {
    const id = connection.connection_id; const card = element('article', undefined, 'card');
    const connector = connectors.find(item => item.connector_id === connection.connector_id); const flow = connection.pending_flow;
    card.append(element('span', principalBadge(connection), 'tag'), element('h3', upstream(connection.external_account_label)),
      recordFields([['Connector', upstream(connectorName(connection.connector_id))], ['State', upstream(connection.state)],
        ['Scopes', (connection.granted_scopes ?? []).map(upstream).join(', ') || 'none recorded'], ['Expires', upstream(connection.secret_expires_at)]]));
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
    if (connector?.auth_mode === 'oauth_pkce' && CONNECTABLE.includes(connector.state) && (connection.principal_kind === 'service_account' || ownPersonal(connection))) {
      card.append(act('connections', 'Sign in again', () => signIn(connection.connector_id, connection.principal_kind, id)));
    }
    card.append(act('connections', 'Show grants', () => openGrants(connection), false),
      act('connections', 'Revoke connection', async () => openAction({ title: 'Revoke connection', submit: 'Revoke connection',
        effect: `Destroys the stored secret for ${principalBadge(connection)} (${upstream(connection.external_account_label)}) and revokes every grant that uses it.`,
        run: async (request, reason) => {
          const result = await send(request, 'revokeMcpConnection', [id], { reason });
          const upstreamFailed = result?.upstream_revocation === 'failed' ? ' The service itself did not confirm revocation; remove the access there too.' : '';
          await recorded(request, `Connection revoked.${upstreamFailed}`, loadConnections, ...(matrix?.connection.connection_id === id ? [() => openGrants(matrix.connection)] : []));
        } })));
    return card;
  }

  async function openGrants(connection) {
    const read = reads.begin('grants'); const id = connection.connection_id;
    matrix = { connection, projects: [] }; clearReview();
    $('mcp-grants-panel').hidden = false; $('mcp-grants-title').textContent = `Grants: ${principalBadge(connection)} · ${upstream(connection.external_account_label)}`;
    $('mcp-grants').replaceChildren(muted('Reading grants…'));
    // A personal connection may be granted only by the person it belongs to.
    $('mcp-grant-form').hidden = connection.state !== 'active' || !(connection.principal_kind === 'service_account' || ownPersonal(connection));
    const response = await ask('projects', read.connectionId, { offset: 0, limit: 100 });
    if (!read.live()) return;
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
    matrix = { connection, projects };
    const select = $('mcp-grant-project'); select.replaceChildren(...projects.map(project => { const option = element('option', upstream(project.name ?? project.id)); option.value = project.id; return option; }));
    select.value = read.project.id;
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
    box.append(element('p', `${tools} · up to ${upstream(grant.max_effect_class)}${grant.allow_unattended ? ' · unattended' : ''} · ${upstream(grant.max_calls_per_day)} a day · until ${upstream(grant.expires_at)}`),
      act('grants', 'Revoke grant', async () => openAction({ title: 'Revoke grant', submit: 'Revoke grant', effect: `${upstream(grant.agent_principal_id)} loses this access in ${upstream(project.name ?? project.id)}.`,
        run: async (request, reason) => {
          await send(request, 'revokeProjectMcpGrant', [project.id, grant.grant_id], { reason });
          await recorded(request, 'Grant revoked.', () => openGrants(matrix.connection));
        } })));
    return box;
  }

  function clearReview() { reviewed = null; $('mcp-grant-review').hidden = true; $('mcp-grant-summary').replaceChildren(); }
  function reviewGrant() {
    clearReview();
    if (!matrix) throw new Error('Choose a connection first.');
    const { connection } = matrix; const project = matrix.projects.find(item => item.id === $('mcp-grant-project').value);
    if (!project) throw new Error('Choose a project.');
    const personal = connection.principal_kind === 'user_delegated'; const days = Number($('mcp-grant-days').value);
    if (!Number.isSafeInteger(days) || days < 1 || days > (personal ? PERSONAL_GRANT_DAYS : 365)) throw new Error(`Expiry must be 1 to ${personal ? PERSONAL_GRANT_DAYS : 365} days.`);
    const text = $('mcp-grant-tools').value.trim();
    if (!text) throw new Error('Name at least one tool, or one tool class.');
    const body = { agent_principal_id: $('mcp-grant-agent').value.trim(), connection_id: connection.connection_id,
      ...($('mcp-grant-selector').value === 'class' ? { tool_class: text } : { tool_names: [...new Set(text.split(/[\s,]+/).filter(Boolean))] }),
      max_effect_class: $('mcp-grant-effect').value, allow_unattended: $('mcp-grant-unattended').checked,
      max_calls_per_day: Number($('mcp-grant-calls').value), expires_at: new Date(Date.now() + days * 86400000).toISOString() };
    if (!body.agent_principal_id) throw new Error('Enter the agent principal ID.');
    if (!Object.hasOwn(EFFECT_TEXT, body.max_effect_class)) throw new Error('Choose the most this grant may do.');
    if (!Number.isSafeInteger(body.max_calls_per_day) || body.max_calls_per_day < 1) throw new Error('Enter the most calls a day.');
    if (personal && body.max_effect_class === 'destructive_or_financial') throw new Error('Irreversible or paid actions are not available through a personal connection.');
    if (body.allow_unattended && body.max_effect_class !== 'read_only') throw new Error('Unattended use is limited to read-only grants.');
    reviewed = { ...reads.begin('grant'), body, projectId: project.id };
    const lines = grantSummary(body, { connection, connectorName: connectorName(connection.connector_id), projectName: project.name ?? project.id });
    $('mcp-grant-summary').replaceChildren(...lines.map(line => element('p', line))); $('mcp-grant-review').hidden = false; fence.apply();
  }
  async function createGrant() {
    const request = reviewed;
    if (!request?.live()) throw new Error('Review the grant again before creating it.');
    await send(request, 'createProjectMcpGrant', [request.projectId], request.body);
    if (!request.live()) return;
    clearReview(); $('mcp-grant-form').reset();
    await recorded(request, 'Grant created.', () => openGrants(matrix.connection));
  }

  async function loadCalls(fresh = true) {
    const read = reads.begin('calls');
    if (fresh || !audit) {
      const value = id => $(id).value.trim() || null;
      audit = { rows: [], filters: { agentId: value('mcp-calls-agent'), personId: value('mcp-calls-person'), connectorId: value('mcp-calls-connector'), outcome: value('mcp-calls-outcome') } };
      $('mcp-calls').replaceChildren(); $('mcp-calls-more').hidden = true;
    }
    const state = audit;
    const response = await ask('listProjectMcpCalls', read.connectionId, read.project.id, { ...state.filters, offset: state.rows.length, limit: CALL_PAGE });
    if (!read.live()) return;
    const page = rows(response, 'calls'); state.rows.push(...page);
    $('mcp-calls-more').hidden = !page.length || !partial(response, page.length, CALL_PAGE);
    $('mcp-calls').replaceChildren(state.rows.length ? table(element, 'Tool calls and refusals', ['Started', 'Agent', 'Connector', 'Tool', 'Effect', 'Permissions used', 'On behalf of', 'Outcome'],
      state.rows.map(call => [call.started_at, call.acting_agent_id, connectorName(call.connector_id), call.tool_name, call.effect_class].map(upstream)
        .concat(principalBadge(call), call.on_behalf_of_principal_id ? upstream(call.on_behalf_of_principal_id) : 'nobody',
          upstream(call.outcome) + (call.refusal_code ? ` (${upstream(call.refusal_code)})` : '')))) : muted('No recorded call matches.'));
  }

  for (const id of ['mcp-register-submit', 'mcp-action-submit', 'mcp-grant-create']) fence.add('panel', $(id));
  const onSubmit = (form, button, work) => $(form).addEventListener('submit', event => {
    event.preventDefault(); guarded(() => (button ? fence.run($(button), work) : work()));
  });
  onSubmit('mcp-register-form', 'mcp-register-submit', register);
  onSubmit('mcp-action-form', 'mcp-action-submit', submitAction);
  onSubmit('mcp-grant-form', null, async () => reviewGrant());
  onSubmit('mcp-calls-form', null, () => loadCalls());
  // Editing the form after a review would otherwise create something other than what was read.
  $('mcp-grant-form').addEventListener('input', clearReview);
  $('mcp-grant-create').addEventListener('click', () => guarded(() => fence.run($('mcp-grant-create'), createGrant)));
  $('mcp-calls-more').addEventListener('click', () => guarded(() => loadCalls(false)));
  $('mcp-connections-refresh').addEventListener('click', () => guarded(loadConnections));

  return {
    async load() {
      $('mcp-owner-only').hidden = isOwner(); $('mcp-content').hidden = !isOwner();
      if (!isOwner()) return;
      const started = tools.scope();
      // Connections name their connector and its sign-in method, so the directory comes first.
      await loadDirectory();
      if (!current(started)) return;
      const results = await Promise.allSettled([loadConnections(), ...(selected ? [open(selected)] : []), ...(matrix ? [openGrants(matrix.connection)] : [])]);
      const failed = results.find(result => result.status === 'rejected');
      if (failed && current(started)) throw failed.reason;
    },
    clear() {
      reads.cancel(); connectors = []; selected = action = matrix = audit = null; clearReview();
      for (const group of ['connector', 'connections', 'grants']) fence.reset(group);
      for (const id of ['mcp-directory', 'mcp-connector-detail', 'mcp-test-result', 'mcp-tools', 'mcp-snapshots', 'mcp-connections', 'mcp-grants', 'mcp-calls']) $(id).replaceChildren();
      for (const id of ['mcp-register-form', 'mcp-action-form', 'mcp-grant-form', 'mcp-calls-form']) $(id).reset();
      for (const id of ['mcp-connector-panel', 'mcp-grants-panel', 'mcp-calls-more']) $(id).hidden = true;
      $('mcp-oauth-status').textContent = ''; $('mcp-action-dialog').close();
    },
    availability: fence.apply,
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
