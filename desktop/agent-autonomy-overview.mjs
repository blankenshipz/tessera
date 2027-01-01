/** Counts and plain-language text for the "Autonomy & guardrails" card of the agents view. Pure: no
 * DOM, no bridge. Replies may be malformed and hold text that an agent or an outside service wrote.
 * Only counts and the involvement level leave this module, as plain text, so no name, account,
 * argument or secret in a record is ever passed on.
 *
 * agents.mjs draws the card and imports this module, which reads agents with its helpers. Nothing
 * here may call them while the modules load.
 */
import { agentField, agentWaits, REPORT_STALE_MS, reportWarning } from './agents.mjs';
import { inboxPage, LEVELS, levelLine, levelText } from './inbox.mjs';
import { countText, HUB_AGENTS, refusedStatus, summarizeGrants } from './mcp-hub-health.mjs';
import { visibleText } from './plan-terms.mjs';

/** Bounds on what one card reads. */
export const AUTONOMY_INBOX_PAGE = 200;
export const AUTONOMY_INBOX_PAGES = 5;
export const AUTONOMY_GRANTS = 200;

export const AUTONOMY_TEXT = {
  reading: 'Reading autonomy and guardrails…',
  refreshing: 'Reading again. What is shown was read earlier.',
  refused: 'The control plane refused a read for this card, so nothing is shown.',
  failed: 'Autonomy and guardrails could not be read. Refresh to retry.',
  empty: 'This project has no hosted agents, no open escalations and no active external MCP grants that you can see.',
  ready: 'Everything on this card was read.',
  atLeast: 'Every part answered, but some counts may be too low.',
  old: 'This was read earlier and may be out of date.',
  missing: 'Could not be read. Refresh to retry.',
  overlap: 'One agent can count in several of these lines, so they do not add up to the total.',
  scope: 'This is the level of the project. A campaign or an agent can have a level of its own.',
  escalations: 'New and seen inbox items that nobody has settled. Snoozed items are left out, as in the inbox count.',
  grants: 'Grants that are neither revoked nor expired. A grant can be used only while its connection is active. An enrolled person sees only the grants they gave.',
};

const isRecord = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);
const isText = value => typeof value === 'string' && value !== '';
const words = value => visibleText(value).slice(0, 400);

/** The HTTP status of a refused read (401, 403 or 404), or null. An error of the inbox and
 * involvement reads carries it as `status`, others as `httpStatus` or only in their fixed words. */
export function autonomyRefusal(error) {
  return refusedStatus(error) ?? ([401, 403, 404].includes(error?.status) ? error.status : null);
}

/** The involvement level of exactly this project. Any other reply is a failed read. */
export function summarizeLevel(view, projectId) {
  if (!isRecord(view) || view.project_id !== projectId || !isText(view.effective_level)) {
    throw new Error('The control plane did not return this project’s involvement level.');
  }
  return { configured: isText(view.configured_level) ? view.configured_level : null, effective: view.effective_level,
    downgrades: Array.isArray(view.downgrades) ? view.downgrades : [] };
}

const optional = (value, type) => value === null || value === undefined || typeof value === type;
const usableAgent = agent => isRecord(agent) && isText(agent.agent) && optional(agent.paused, 'boolean') && optional(agent.killed, 'boolean') &&
  optional(agentField(agent, 'state'), 'string');
/** Agents by posture, as their hosts last reported them. The postures overlap: a pause does not stop
 * an open run, and a run can wait while the agent is paused.
 * - running: the reported state is `running`, whatever else holds the agent.
 * - killed: the project kill is active, or the reported state says that it ended the last run.
 * - paused: paused and not killed, because the kill takes precedence as in the agent list.
 * - stopped: the last run was stopped by a person or a safety limit, and the agent is not killed.
 * - waiting: a run waits for an unknown outcome. mayWait: a run may, but the host did not say why. */
export function summarizePostures(reply, now = Date.now()) {
  if (!Array.isArray(reply?.agents)) throw new Error('The control plane did not return hosted agents.');
  const found = { total: 0, running: 0, paused: 0, stopped: 0, killed: 0, waiting: 0, mayWait: 0, stale: 0, malformed: 0, partial: false };
  for (const agent of reply.agents) {
    if (!usableAgent(agent)) { found.malformed += 1; continue; }
    const state = agentField(agent, 'state'); const waits = new Set(agentWaits(agent).map(wait => wait.key));
    found.total += 1;
    if (state === 'running') found.running += 1;
    if (waits.has('killed')) found.killed += 1;
    else {
      if (waits.has('paused')) found.paused += 1;
      if (state === 'stopped') found.stopped += 1;
    }
    if (waits.has('waiting_outcome')) found.waiting += 1;
    else if (waits.has('parked_unknown') || waits.has('parked_unreported')) found.mayWait += 1;
    if (reportWarning(agent, now)) found.stale += 1;
  }
  // The control plane lists at most this many and does not say when it left some out.
  return { ...found, capped: reply.agents.length >= HUB_AGENTS, partial: found.malformed > 0 || reply.agents.length >= HUB_AGENTS };
}

/** Read the inbox of one project, a bounded number of pages. `more`: items remain unread. */
export async function readInboxPages(fetchPage, pages = AUTONOMY_INBOX_PAGES) {
  const found = []; let cursor = null;
  for (let page = 0; page < pages; page++) {
    const response = inboxPage(await fetchPage(cursor));
    found.push(response); cursor = response.next_cursor;
    if (cursor === null) return { pages: found, more: false };
  }
  return { pages: found, more: true };
}
/** The undecided items of the project: `open` and `acknowledged`, each once. An item that moved
 * between two pages while they were read is not counted twice. */
export function summarizeEscalations({ pages, more }, projectId) {
  const found = { open: 0, overdue: 0, malformed: 0, foreign: 0, unavailable: false, more, partial: false }; const seen = new Set();
  for (const page of pages) {
    if (page.sources_unavailable.length) found.unavailable = true;
    for (const item of page.items) {
      if (!isRecord(item) || !isText(item.item_id) || !['open', 'acknowledged', 'snoozed', 'closed'].includes(item.state)) { found.malformed += 1; continue; }
      if (seen.has(item.item_id)) continue;
      seen.add(item.item_id);
      if (item.project_id !== undefined && item.project_id !== projectId) { found.foreign += 1; continue; }
      if (!['open', 'acknowledged'].includes(item.state)) continue;
      found.open += 1; if (item.overdue === true) found.overdue += 1;
    }
  }
  return { ...found, partial: more || found.unavailable || found.malformed > 0 };
}

/** Active grants, with those past their expiry counted apart: they allow nothing. */
export function summarizeProjectGrants(reply, now = Date.now()) {
  if (!Array.isArray(reply?.grants)) throw new Error('The control plane did not return MCP grants.');
  // A full page can be the last one. Only a reply that does not say so leaves that open.
  const more = reply.next_offset === undefined ? reply.grants.length >= AUTONOMY_GRANTS : reply.next_offset !== null;
  const { active, expired, malformed } = summarizeGrants([{ grants: reply.grants, more }], [], { now });
  return { active, expired, malformed, more, partial: more || malformed > 0 };
}

const TITLES = { level: 'Involvement level', agents: 'Hosted agents', escalations: 'Open escalations', grants: 'Active external MCP grants' };
export const AUTONOMY_PARTS = Object.keys(TITLES);

/** The card after a read. `fresh` maps each part to its summary, or null where the read failed. A
 * failed part keeps its earlier value, marked `old`, or is null when there is none. */
export function mergeAutonomy(previous, fresh) {
  return Object.fromEntries(AUTONOMY_PARTS.map(name => {
    const before = previous?.[name];
    return [name, fresh[name] ? { value: fresh[name], old: false } : before ? { ...before, old: true } : null];
  }));
}
/** failed: nothing to show. partial: a part is missing or old. atLeast: every part answered, but a
 * count may be too low. empty: everything was read in full and there is nothing to count. */
export function autonomyState(card) {
  const parts = AUTONOMY_PARTS.map(name => card?.[name] ?? null);
  if (parts.every(part => !part)) return 'failed';
  if (parts.some(part => !part || part.old)) return 'partial';
  const { agents: { value: agents }, escalations: { value: inbox }, grants: { value: grants } } = card;
  if ([agents, inbox, grants].some(part => part.partial)) return 'atLeast';
  const nothing = !agents.total && !inbox.open && !inbox.foreign && !grants.active && !grants.expired;
  return nothing ? 'empty' : 'ready';
}
/** What the status line says once a read has ended. */
export function autonomyStatus(card) {
  const state = autonomyState(card);
  if (state !== 'partial') return AUTONOMY_TEXT[state];
  const named = match => AUTONOMY_PARTS.filter(name => match(card[name])).map(name => TITLES[name]).join(', ');
  const old = named(part => part?.old); const missing = named(part => !part);
  return [old && `Could not be read again: ${old}. What is shown for this was read earlier and may be out of date.`,
    missing && `Could not be read: ${missing}. Refresh to retry.`].filter(Boolean).join(' ');
}

function levelRow({ configured, effective, downgrades }) {
  const value = words(levelLine({ configured_level: configured, effective_level: effective, downgrades }));
  const lowered = LEVELS.includes(effective) && LEVELS.indexOf(configured) > LEVELS.indexOf(effective);
  return { value, details: [words(levelText(effective)),
    !configured && !downgrades.length && 'No level is set for this project.',
    lowered && !downgrades.length && `The project is set to a higher level. ${words(levelText(configured))} Why it was lowered was not reported.`,
    AUTONOMY_TEXT.scope] };
}
function agentsRow(found) {
  const { total, malformed, partial, capped } = found; const count = name => countText(found[name], partial);
  if (!total && !partial) return { value: 'None', details: ['No hosted agent has reported or been addressed in this project.'] };
  return { value: `${countText(total, partial)} in this project`, details: [
    `Running: ${count('running')}. The host last reported a run at work; a pause does not stop it.`,
    `Paused: ${count('paused')}. No new run starts.`,
    `Stopped: ${count('stopped')}. A person or a safety limit stopped the last run; a new one may start.`,
    `Killed: ${count('killed')}. The project kill is active or ended the last run. These are not counted as paused or stopped.`,
    `Waiting on an unknown outcome: ${count('waiting')}. A sent request may or may not have taken effect.`,
    found.mayWait > 0 && `May be waiting on an unknown outcome: ${count('mayWait')} more. The host did not report why a run waits.`,
    AUTONOMY_TEXT.overlap,
    found.stale > 0 && `${found.stale} agent(s) have not reported for more than ${REPORT_STALE_MS / 60000} minutes, or never did, so what they do now may differ.`,
    malformed > 0 && `${malformed} agent record(s) could not be recognized and are not counted.`,
    capped && `The control plane lists at most ${HUB_AGENTS} agents, so there may be more.`] };
}
function escalationsRow({ open, overdue, malformed, foreign, unavailable, more, partial }) {
  return { value: `${countText(open, partial)} waiting for you`, details: [
    overdue > 0 && `Overdue: ${countText(overdue, partial)}.`, AUTONOMY_TEXT.escalations,
    more && 'There are more items than were read here. Open the inbox to see them.',
    unavailable && 'Some sources of the inbox could not be read, so items may be missing.',
    malformed > 0 && `${malformed} item(s) could not be recognized and are not counted.`,
    foreign > 0 && `${foreign} item(s) do not belong to this project and are not counted.`] };
}
function grantsRow({ active, expired, malformed, more, partial }) {
  return { value: countText(active, partial), details: [
    expired > 0 && `Expired but still listed: ${countText(expired, partial)}. They allow nothing.`, AUTONOMY_TEXT.grants,
    more && 'There are more grants than were read here.',
    malformed > 0 && `${malformed} grant record(s) could not be recognized and are not counted.`] };
}
const ROWS = { level: levelRow, agents: agentsRow, escalations: escalationsRow, grants: grantsRow };

/** One row for each part, as plain text. `warning` marks a part that is old or missing. An empty
 * project shows only its level and its grants, because the status line says the rest and the grants
 * row says whose grants are counted; a failed card has no rows. */
export function autonomyRows(card) {
  const state = autonomyState(card);
  if (state === 'failed') return [];
  return (state === 'empty' ? ['level', 'grants'] : AUTONOMY_PARTS).map(name => {
    const part = card[name];
    if (!part) return { name, title: TITLES[name], value: 'Not known', details: [], warning: AUTONOMY_TEXT.missing };
    const { value, details } = ROWS[name](part.value);
    return { name, title: TITLES[name], value, details: details.filter(Boolean), warning: part.old ? AUTONOMY_TEXT.old : null };
  });
}
