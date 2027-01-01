/** Counts and plain-language text for the MCP Connector Hub overview. Pure: no DOM, no bridge.
 * Records come from third parties and may be malformed. Only counts and the named identifiers
 * below leave this module, so a secret, an argument or a result in a record is never passed on.
 * Identifiers are raw untrusted text; the view makes them safe to show.
 */
import { agentField, agentWaits, reportWarning } from './agents.mjs';

/** Bounds on what one overview reads. */
export const HUB_CONNECTORS = 25;
export const HUB_CALL_PAGES = 2;
/** The control plane lists at most this many hosted agents, and does not say when it left some out. */
export const HUB_AGENTS = 200;
/** Newest calls listed by name; the count covers all that were read. */
export const HUB_LISTED = 5;

export const HUB_TEXT = {
  empty: 'No connectors or connections yet.',
  added: 'Runs and calls were not read, because nothing was registered at the last full read. Choose Refresh overview to read them.',
  waiting: 'A run sent a request that can change something, such as an external tool call or a campaign submission, and no definite answer came back. It may or may not have taken effect. Check the outside service or the campaign list before you ask for the same work again. There is nothing to approve here.',
  unclear: 'A run may be waiting for the same reason, but the host did not report why. Read the agent’s log in Hosted agents before you ask for the same work again.',
  stale: 'The host of these agents has not reported lately, or never did, so what they do now may differ.',
  unknown: 'An external tool call was sent, but no definite answer was recorded. It may have taken effect. Check the outside service, and do not repeat the call before you have. The record stays in the audit after you have checked it.',
  ownerOnly: 'The call audit covers everyone in the project, so only the root owner sees it here. It was not requested.',
  tainted: 'Not counted here: steps that a guardrail refused because the run had read outside content (tainted_run). They are recorded in each agent’s log under Hosted agents, not in the call audit. There is nothing to approve. If you want the change, check it and make it yourself.',
  health: 'Agents cannot use a connector that is a draft or quarantined. A degraded one allows reads only. Open the connector below to see why, or to test it again.',
  usable: 'A grant can be used only while its connection is active. An active grant on any other connection allows nothing until that connection is active again.',
};

const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const id = value => (typeof value === 'string' && value ? value : null);
const listOf = value => (Array.isArray(value) ? value : []);

/** The HTTP status of a refused read (401, 403 or 404), or null. Electron passes on only the
 * message of an error, so the fixed words are read where the status is missing. */
export function refusedStatus(error) {
  const status = error?.httpStatus ?? Number(/Control request failed \((\d{3})\)/.exec(error?.message ?? '')?.[1]);
  return [401, 403, 404].includes(status) ? status : null;
}

const STATES = { active: 'active', pending: 'pending', reauth_required: 'reauth', revoked: 'revoked' };
/** active, pending, reauth, revoked, or malformed for a record that cannot be relied on. */
export function connectionStatus(record) {
  if (!isRecord(record) || !id(record.connection_id) || !id(record.connector_id)
    || typeof record.state !== 'string' || !Object.hasOwn(STATES, record.state)) return 'malformed';
  return STATES[record.state];
}
/** Whether a finished sign-in waits for this person's confirmation. It says nothing about the state:
 * renewing an active connection moves it to `reauth_required` until the account is confirmed. */
const confirming = record => record.state !== 'revoked' && isRecord(record.pending_flow);

/** Each record is in one group, by its state. `toConfirm` counts across the groups, and `stopped` those
 * among them whose access has stopped until the account is confirmed. */
export function summarizeConnections(records, partial = false) {
  const counts = { total: 0, active: 0, pending: 0, reauth: 0, revoked: 0, malformed: 0, toConfirm: 0, stopped: 0, partial };
  for (const record of listOf(records)) {
    const status = connectionStatus(record); counts.total += 1; counts[status] += 1;
    if (status === 'malformed' || !confirming(record)) continue;
    counts.toConfirm += 1; if (status === 'reauth') counts.stopped += 1;
  }
  return counts;
}

const CONNECTOR_STATES = { draft: 'draft', pending_admission: 'draft', active: 'active', degraded: 'degraded', quarantined: 'quarantined' };
/** `readable` names the connectors whose tools are worth reading: a revoked one has none in use.
 * `failedTest` counts those among them whose last handshake failed, whatever their state is. */
export function summarizeConnectors(records) {
  const found = { total: 0, active: 0, draft: 0, degraded: 0, quarantined: 0, revoked: 0, other: 0, malformed: 0, failedTest: 0, readable: [] };
  for (const record of listOf(records)) {
    found.total += 1;
    if (!isRecord(record) || !id(record.connector_id) || !id(record.state)) found.malformed += 1;
    else if (record.state === 'revoked') found.revoked += 1;
    else {
      found[Object.hasOwn(CONNECTOR_STATES, record.state) ? CONNECTOR_STATES[record.state] : 'other'] += 1;
      if (record.last_handshake?.ok === false) found.failedTest += 1;
      found.readable.push(record.connector_id);
    }
  }
  return found;
}

/** `details`: one connector record for each one read, or null where the read failed. A tool is
 * reviewed when the owner saved a policy for it. */
export function summarizeTools(details, notRead = 0) {
  const counts = { reviewed: 0, unreviewed: 0, quarantined: 0, malformed: 0, connectors: 0, failed: 0, notRead };
  for (const detail of listOf(details)) {
    if (!isRecord(detail) || !Array.isArray(detail.tools)) { counts.failed += 1; continue; }
    counts.connectors += 1;
    for (const tool of detail.tools) {
      if (!isRecord(tool) || !id(tool.upstream_name)) { counts.malformed += 1; continue; }
      counts[tool.policy_set === true ? 'reviewed' : 'unreviewed'] += 1;
      if (tool.quarantined === true) counts.quarantined += 1;
    }
  }
  return { ...counts, partial: counts.failed > 0 || notRead > 0 };
}

const STATE_TEXT = { active: 'active', pending: 'not finished or not yet confirmed', reauth: 'needs sign-in again', revoked: 'revoked' };
/** The state of a connection in the grants table, in fixed words. */
export function connectionStateText(row) {
  const state = STATE_TEXT[row.status] ?? 'not known';
  if (!row.confirming) return state;
  return row.status === 'reauth' ? `${state}; access has stopped until you confirm the account` : `${state}; a finished sign-in waits for your confirmation`;
}

const lapsed = (grant, now) => grant.expired === true || Date.parse(grant.expires_at) <= now;
/** `columns`: `{ grants, more }` for each project read, with null grants where the read failed.
 * A grant past its expiry allows nothing, so it is counted apart although it is not revoked. */
export function summarizeGrants(columns, connections, { moreProjects = false, now = Date.now() } = {}) {
  const found = { active: 0, expired: 0, malformed: 0, unlisted: 0, projects: 0, failed: 0, moreProjects, moreGrants: false, connections: [] };
  const byConnection = new Map();
  for (const record of listOf(connections)) {
    const status = connectionStatus(record);
    if (status !== 'malformed') byConnection.set(record.connection_id, { connectionId: record.connection_id, connectorId: record.connector_id, label: id(record.external_account_label), status,
      confirming: confirming(record), active: 0, expired: 0 });
  }
  for (const column of listOf(columns)) {
    if (!Array.isArray(column?.grants)) { found.failed += 1; continue; }
    found.projects += 1; found.moreGrants ||= column.more === true;
    for (const grant of column.grants) {
      if (!isRecord(grant) || !id(grant.connection_id) || (grant.status !== undefined && grant.status !== 'active')) { found.malformed += 1; continue; }
      const kind = lapsed(grant, now) ? 'expired' : 'active'; const row = byConnection.get(grant.connection_id);
      found[kind] += 1;
      if (row) row[kind] += 1; else if (kind === 'active') found.unlisted += 1;
    }
  }
  found.connections = [...byConnection.values()].filter(row => row.status !== 'revoked' || row.active || row.expired);
  return { ...found, partial: found.failed > 0 || moreProjects || found.moreGrants };
}

/** Agents with a run that waits for an unknown outcome, or that may. */
export function summarizeAgents(agents, now = Date.now()) {
  const found = { agents: 0, waiting: [], waitingRuns: 0, unclear: [], stale: 0, malformed: 0, partial: listOf(agents).length >= HUB_AGENTS };
  for (const agent of listOf(agents)) {
    if (!isRecord(agent) || !id(agent.agent)) { found.malformed += 1; continue; }
    found.agents += 1;
    const waits = agentWaits(agent); const wait = waits.find(item => item.key === 'waiting_outcome');
    if (wait) {
      const runs = listOf(agentField(agent, 'parked_runs')).filter(run => run?.state === 'waiting_outcome').map(run => id(run.run_id)).filter(Boolean);
      found.waiting.push({ agent: agent.agent, count: wait.runs, runs, since: wait.since }); found.waitingRuns += wait.runs;
    }
    if (waits.some(item => ['parked_unknown', 'parked_unreported'].includes(item.key))) found.unclear.push(agent.agent);
    if (reportWarning(agent, now)) found.stale += 1;
  }
  return found;
}

const callItem = call => ({ callId: id(call.call_id), tool: id(call.tool_name), connectorId: id(call.connector_id), connectorName: id(call.connector_name),
  agent: id(call.acting_agent_id), run: id(call.run_id), startedAt: id(call.started_at) });
/** The calls with an unknown outcome among the ledger rows read, newest first. A row that two pages both
 * hold, because a call was recorded between them, counts once. */
export function summarizeCalls(calls, partial = false) {
  const seen = new Set(); const found = { count: 0, items: [], malformed: 0, partial };
  for (const call of listOf(calls)) {
    if (!isRecord(call) || !id(call.outcome)) { found.malformed += 1; continue; }
    if (call.outcome !== 'outcome_unknown') continue;
    if (id(call.call_id)) { if (seen.has(call.call_id)) continue; seen.add(call.call_id); }
    found.count += 1;
    if (found.items.length < HUB_LISTED) found.items.push(callItem(call));
  }
  return found;
}

const SECTIONS = ['connectors', 'connections', 'tools', 'grants', 'agents', 'unknownCalls'];
/** The overview after a read. A part that could not be read keeps its earlier value, marked `old`,
 * or is null when there is none. `fresh` maps each part to its summary, or null. `lists` gives
 * `{ readAt, old }` for a part that was summarized from a list read at another time. `ownerOnly`: the
 * calls were not requested, so they are neither old nor missing, and an earlier value is dropped. */
export function mergeOverview(previous, fresh, readAt, lists = {}, ownerOnly = false) {
  const next = {};
  for (const name of SECTIONS) {
    const before = previous?.[name];
    next[name] = fresh[name] ? { value: fresh[name], readAt, old: false, ...lists[name] } : before ? { ...before, old: true } : null;
  }
  if (ownerOnly) next.unknownCalls = null;
  const { connectors, connections } = next;
  const empty = connectors?.value.total === 0 && connections?.value.total === 0;
  // With nothing registered the other parts are not read, so they are neither old nor missing.
  const parts = (empty ? ['connectors', 'connections'] : SECTIONS.filter(name => !(ownerOnly && name === 'unknownCalls'))).map(name => next[name]);
  if (empty) for (const name of SECTIONS.slice(2)) next[name] = null;
  return { ...next, empty, old: parts.some(part => part?.old), missing: parts.some(part => !part) };
}

/** A count that says when more may exist. */
export function countText(count, partial) { return partial ? `at least ${count}` : String(count); }

/** What a connection needs from a person, in fixed words, or null when it needs nothing. A revoked
 * connection never does. A malformed record cannot be judged, so it is null here and counted below. */
export function connectionNeed(record) {
  const status = connectionStatus(record);
  if (status === 'malformed' || status === 'revoked' || (status === 'active' && !confirming(record))) return null;
  return connectionStateText({ status, confirming: confirming(record) });
}

/** The connections that need a person, and how many records could not be judged. */
export function attentionConnections(records, partial = false) {
  const found = { total: listOf(records).length, items: [], malformed: 0, partial };
  for (const record of listOf(records)) {
    if (connectionStatus(record) === 'malformed') { found.malformed += 1; continue; }
    const need = connectionNeed(record);
    if (need) found.items.push({ connectionId: record.connection_id, connectorId: record.connector_id, label: id(record.external_account_label), need });
  }
  return found;
}

/** What a set of connections leaves open. `part`: `{ value, old }`, or null when it was never read. */
export function connectionGaps(part) {
  if (!part) return ['The connections could not be read.'];
  return [part.old && 'The connections could not be refreshed and may be out of date.',
    part.value.partial && 'There are more connections than were read.',
    part.value.malformed && `${part.value.malformed} connection record(s) could not be recognized, so they were not checked.`].filter(Boolean);
}

/** Everything that needs a person, with `gaps`: why more may need one than was found. Only without a gap
 * does a count of zero mean that nothing does. Each part is `{ value, old }`, or null when not read.
 * `empty`: nothing is registered, so runs and calls were not read on purpose. `ownerOnly`: the calls were
 * not requested for this person, which is a gap too. */
export function summarizeAttention({ connectors, connections, agents, unknownCalls: audit, empty = false, changed = false, ownerOnly = false }) {
  const unknownCalls = ownerOnly ? null : audit;
  const counts = { connections: connections?.value.items.length ?? 0, runs: agents?.value.waitingRuns ?? 0, calls: unknownCalls?.value.count ?? 0 };
  const unlisted = empty && connections?.value.total === 0; const gaps = connectionGaps(connections);
  if (!connectors) gaps.push('The connectors could not be read.');
  else if (connectors.old) gaps.push('The connectors could not be refreshed and may be out of date.');
  if (!unlisted) {
    const { value: hosted, old } = agents ?? {}; const { value: calls, old: callsOld } = unknownCalls ?? {};
    gaps.push(...[!hosted && 'The hosted agents could not be read.', old && 'The hosted agents could not be refreshed and may be out of date.',
      hosted?.partial && `Only the first ${HUB_AGENTS} hosted agents can be read.`, hosted?.malformed && `${hosted.malformed} agent record(s) could not be recognized.`,
      hosted?.unclear.length && `${hosted.unclear.length} agent(s) have a wait that was not explained.`,
      hosted?.stale && `${hosted.stale} agent(s) have not reported lately, or never did.`,
      ownerOnly ? HUB_TEXT.ownerOnly : !calls && 'The call audit could not be read.', callsOld && 'The call audit could not be refreshed and may be out of date.',
      calls?.partial && 'Only the newest records of the call audit were read.', calls?.malformed && `${calls.malformed} audit record(s) could not be recognized.`].filter(Boolean));
  }
  if (changed) gaps.push('Something was changed on this page, or may have been, since the last full read.');
  return { ...counts, count: counts.connections + counts.runs + counts.calls, known: Boolean(connections || agents || unknownCalls), unlisted, ownerOnly, gaps };
}

/** The label of a filter button. A count that may leave something out says so. */
export function attentionLabel({ count, known, gaps }) {
  return `Needs attention (${!known ? 'not known' : gaps.length ? `${count} found, incomplete` : count})`;
}

/** The same in a sentence. "Nothing" is said only when everything was read. */
export function attentionText({ count, connections, runs, calls, known, unlisted, ownerOnly, gaps }) {
  const found = !known ? 'What needs attention is not known.'
    : count ? `Needs attention: ${connections} connection(s)${ownerOnly ? ` and ${runs} waiting run(s)` : `, ${runs} waiting run(s) and ${calls} call(s) with an unknown outcome`}.`
      : gaps.length ? 'Nothing was found in what was read, but something may still need attention.'
        : unlisted ? 'No connectors or connections yet, so runs and calls were not read.' : 'Nothing needs attention.';
  return [found, ...gaps].join(' ');
}

/** What the tool and grant counts leave out, in words. */
export function toolGaps(tools) {
  return [tools.failed && `The tools of ${tools.failed} connector(s) could not be read.`,
    tools.notRead && `The tools of ${tools.notRead} more connector(s) were not read, because one overview reads at most ${HUB_CONNECTORS}.`,
    tools.malformed && `${tools.malformed} tool record(s) could not be recognized and are not counted.`].filter(Boolean);
}
export function grantGaps(grants) {
  return [grants.failed && `The grants of ${grants.failed} project(s) could not be read.`,
    grants.moreProjects && `Only ${grants.projects + grants.failed} project(s) were tried, starting with the current one. There may be more.`,
    grants.moreGrants && 'Some projects have more grants than were read.',
    grants.unlisted && `${grants.unlisted} active grant(s) use a connection that is not in the list read here.`,
    grants.malformed && `${grants.malformed} grant record(s) could not be recognized and are not counted.`].filter(Boolean);
}
