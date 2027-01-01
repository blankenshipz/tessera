/** Hosted agents view: owner-only status, questions, messages, controls and log tail.
 * Agent text is untrusted data and is only ever written as text.
 */
import { AUTONOMY_GRANTS, AUTONOMY_INBOX_PAGE, AUTONOMY_TEXT, autonomyRefusal, autonomyRows, autonomyStatus, mergeAutonomy, readInboxPages,
  summarizeEscalations, summarizeLevel, summarizePostures, summarizeProjectGrants } from './agent-autonomy-overview.mjs';
import { MEMORY_READS, MEMORY_TEXT, memoryRows, memoryStatus, mergeMemory, readContextPages, summarizeContexts, summarizeMemory } from './agent-memory-overview.mjs';
import { createInboxData, inboxError, levelLine, levelName } from './inbox.mjs';
import { cents, createFence, createReads, plainCode, shown, table } from './view-tools.mjs';

const TAIL_ENTRIES = 300;
const TAIL_PAGES = 25;
/** A host reports at least once a minute; older than this, its report may be out of date. */
export const REPORT_STALE_MS = 3 * 60 * 1000;
/** Levels are read one agent at a time, so a long list reads only the first ones. */
export const LEVELS_READ = 12;
const HARNESS = {
  harness_stuck: 'the loop guard stopped a stuck run',
  harness_budget: 'a loop budget ended the run',
  control_unreachable: 'the agent host could not reach the control plane',
  provider_unavailable: 'the model provider kept failing',
};
const RUN_STATES = {
  idle: 'Idle', running: 'Working', waiting_owner: 'Waiting for your answer', waiting_campaign: 'Waiting for a campaign',
  waiting_outcome: 'Waiting: outcome of a sent request unknown', waiting_signals: 'Waiting: stop and pause signals unreadable',
  waiting_provider: 'Waiting for the model provider', waiting_ledger: 'Waiting for the spend ledger', paused: 'Paused',
  completed: 'Ended normally', failed: 'Failed', stopped: 'Stopped by a person or a safety limit', killed: 'Ended by the project kill',
  step_limit: 'Reached its step limit', budget_exhausted: 'Reached a spending limit',
  tick_failed: 'Host error', profile_refused: 'Not started: profile refused', toolset_refused: 'Not started: tools refused',
};
/** Why an agent does not go on, and what is safe to do. Most urgent first. */
const WAITS = {
  killed: ['The project kill is active', 'No agent of this project runs until a person clears it.', 'Clear it with the command line once the reason for it is dealt with. Resuming an agent does not clear it.'],
  waiting_outcome: ['A request was sent and its outcome is unknown',
    'A run sent something that can change a record or an outside service, such as a campaign submission or an external tool call. No definite answer came back, for example after a timeout or a restart. It may or may not have taken effect.',
    'There is nothing to approve or repeat here. The host keeps asking about the same request, and the run goes on once there is a definite answer. Check the campaign list or the outside service before you ask for the same work again. Stopping the run does not settle the request.'],
  parked_unknown: ['Another run waits, and the reason was not reported', 'It may have sent a request whose outcome is unknown, so that work may already have been done.',
    'Read the agent’s log. Until you know, do not ask for the same work again: check the campaign list or the outside service first.'],
  parked_unreported: ['Other waiting runs may not be shown', 'The report does not list every waiting run. One of them may have sent a request whose outcome is unknown.',
    'Read the agent’s log. Until you know, do not ask for the same work again: check the campaign list or the outside service first.'],
  paused: ['This agent is paused', 'No new run starts and no waiting run goes on while it is paused.', 'Resume the agent when you want it to go on.'],
  waiting_owner: ['A question waits for you', 'A run asked a question and does not go on without your answer.',
    'Answer it under Open questions or in the inbox. An answer is information, not an approval.'],
  waiting_signals: ['Stop and pause signals cannot be read', 'The host cannot read them from the control plane, so the run does not go on.',
    'Check that the control plane is reachable from the host. The run goes on by itself, or ends at its time limit.'],
  waiting_provider: ['The model provider is not answering', 'The provider asked for a longer wait or keeps failing.',
    'Nothing to do now: the host tries again by itself. If this lasts for hours, check the provider account.'],
  waiting_ledger: ['The spend ledger does not answer', 'No cost can be reserved, so the run makes no model call.',
    'Check the control plane. The run goes on by itself, or ends at its time limit.'],
  waiting_campaign: ['A campaign has to move first', 'A run waits for one of its campaigns.', 'Nothing to do unless that campaign waits for you in the inbox.'],
  agent_unhealthy: ['The last runs failed', 'Its last wake failed too often and was given up.', 'Read the agent’s log and fix the cause. An earlier run may already have done part of the work, so check the campaign list or the outside service before you ask for it again.'],
  tick_failed: ['The host had an error with this agent', 'The host could not finish its last pass over this agent and tries again.', 'If this stays, read the log of the host service.'],
  profile_refused: ['The host does not run this agent', 'Its profile or policy is missing, unsafe or invalid.', 'Fix the agent’s files on the host. The host tries again by itself.'],
  toolset_refused: ['The host does not run this agent', 'The control plane no longer offers one of its tools as the host expects.', 'Update the host’s tool manifest or the agent’s tool list.'],
};
/** Why a run ended, where the state alone does not say it. */
const RUN_ENDS = {
  answer_truncated: 'its answer was cut off', answer_empty: 'its answer had no text', answer_refused: 'the model refused to answer', no_progress: 'the same call kept giving the same result',
  stuck: 'several steps in a row brought nothing new', wall_clock: 'its time limit passed', provider_retries_exhausted: 'the model provider kept failing',
  spend_ledger_unavailable: 'the spend ledger did not answer', model_spend_unsettled: 'the cost of a model call could not be settled', run_quarantined: 'the host gave up on the run',
  signals_unavailable: 'stop and pause signals could not be read', model_call_failed: 'a model call failed', run_stopped: 'a person stopped it',
};
/** Refused or uncertain steps in a log, with what is safe to do. None of them may be forced. */
const LOG_NOTES = {
  tainted_run: 'A guardrail refused a step: this run read content from outside, so it may not change platform records itself. This is not an error and cannot be approved here. If you want the change, check it and make it yourself.',
  submission_outcome_unknown: 'A campaign was not submitted again: the same specification was already sent and may have created a campaign. Look for it in the campaign list before you do anything else.',
  tool_call_uncertain: 'An external tool call may have taken effect, and it is not sent again. Check the outside service before you ask for the same change.',
  outcome_unknown: 'At this point it was uncertain whether a request that can change something had taken effect. A later entry may settle it. Until one does, do not repeat the work: check the campaign list or the outside service first.',
  approval_required: 'An external tool call needs a person’s approval. Nothing was sent. Look at the pending tool approvals in the agents view.',
};
LOG_NOTES.outcome_unknown_needs_owner = LOG_NOTES.tool_call_uncertain;
for (const code of ['commit_outcome_unknown', 'subtask_outcome_unknown']) LOG_NOTES[code] = LOG_NOTES.outcome_unknown;
const own = (map, name) => (typeof name === 'string' && Object.hasOwn(map, name) ? map[name] : undefined);
const CONTROLS = {
  pause: { method: 'pauseAgent', kind: 'paused', title: 'Pause agent', submit: 'Request pause', effect: 'No new run or resume starts while the agent is paused. An open run is not stopped.' },
  resume: { method: 'resumeAgent', kind: 'resumed', title: 'Resume agent', submit: 'Request resume', effect: 'Clears the pause flag so the host may start runs again. It does not clear a project kill.' },
  stop: { method: 'stopAgent', kind: 'stop_requested', title: 'Stop open runs', submit: 'Request stop', effect: 'Asks the host to stop the runs it last reported as open. It does not pause the agent or cancel its campaigns.' },
};

/** A status field from the owner summary, else from the host's raw report, else null.
 * Older control planes omit the newer fields from the summary. */
export function agentField(agent, name) { return agent?.[name] ?? agent?.status?.[name] ?? null; }

export function harnessText(code) { return code ? own(HARNESS, code) ?? plainCode(code) : 'none reported'; }

export function runStateText(state) { return state ? own(RUN_STATES, state) ?? plainCode(state) : 'Not reported'; }

/** The state for a list. The owner's own controls come first; they hold whatever the host reports. */
export function agentTag(agent) {
  return agent?.killed ? 'Project kill active' : agent?.paused ? 'Paused' : runStateText(agentField(agent, 'state'));
}

/** The states a run can be parked in, beside the owner's own pause. */
const PARKED = ['waiting_outcome', 'waiting_signals', 'waiting_provider', 'waiting_ledger', 'waiting_owner', 'waiting_campaign'];
/** Every parked run, or null when the host does not report them. An entry without a state this
 * client knows still counts: that run may wait for an unknown outcome. */
function parkedRuns(agent) {
  const runs = agentField(agent, 'parked_runs');
  return Array.isArray(runs) ? runs.map(run => (run && typeof run === 'object' ? run : {})) : null;
}
/** Everything that keeps an agent from going on, most urgent first. A run can wait while another
 * one works, so the reported state alone is not enough. */
export function agentWaits(agent) {
  const health = agentField(agent, 'health') ?? {}; const parked = parkedRuns(agent);
  const found = new Set([agentField(agent, 'state'), health.state, health.code]); const since = new Map(); const runs = new Map();
  const park = (key, at) => {
    found.add(key); const from = at ? moment(at) : null; const first = since.get(key);
    if (from && (!first || from < first)) since.set(key, from);
  };
  if (agent?.killed) found.add('killed');
  if (agent?.paused) found.add('paused');
  if (agentField(agent, 'waiting_questions')?.length) found.add('waiting_owner');
  if (waitingCampaignRows(agent).length) found.add('waiting_campaign');
  // `parked_since` belongs to the parked run, which need not be what `code` names.
  if (PARKED.includes(health.code)) park(health.code, health.parked_since);
  for (const run of parked ?? []) {
    if (run.state === 'paused') continue; // The owner's own flag says this.
    const key = PARKED.includes(run.state) ? run.state : 'parked_unknown';
    park(key, run.parked_since); runs.set(key, (runs.get(key) ?? 0) + 1);
  }
  // Only a failure or one parked run is named here, so others may wait behind it.
  if (!parked && !found.has('waiting_outcome')) {
    if (health.parked_since && !PARKED.includes(health.code)) park('parked_unknown', health.parked_since);
    else if (typeof health.code === 'string' && Object.hasOwn(WAITS, health.code)) found.add('parked_unreported');
  }
  return Object.keys(WAITS).filter(key => found.has(key)).map(key => {
    const [title, why, next] = WAITS[key];
    return { key, title, why, next, since: since.get(key) ?? null, runs: runs.get(key) ?? 1 };
  });
}
/** Why it waits, how many runs do and since when. */
export function waitText(wait) {
  if (wait.runs > 1) return `${wait.why} ${wait.runs} runs wait like this${wait.since ? `, the first since ${wait.since}` : ''}.`;
  return `${wait.why}${wait.since ? ` Waiting since ${wait.since}.` : ''}`;
}

/** Why the reported state may be wrong now, or null. */
export function reportWarning(agent, now = Date.now()) {
  if (!agent?.reported_at) return 'The host has not reported yet, so what this agent does is unknown.';
  const at = Date.parse(agent.reported_at);
  return now - at > REPORT_STALE_MS ? 'The host has not reported for more than 3 minutes. What is shown is its last report and may be out of date.' : null;
}

/** What the refused or uncertain steps among these log entries mean, each once. */
export function logNotes(entries) {
  return [...new Set(entries.map(entry => own(LOG_NOTES, entry?.code)).filter(Boolean))];
}

export function lastRunText(agent) {
  const last = agentField(agent, 'last_run_outcome');
  if (!last) return 'none reported';
  if (typeof last !== 'object') return shown(last);
  if (!last.run_id && !last.state && !last.code) return 'none reported';
  const known = last.code && last.code !== last.state && !['budget_exceeded', 'killed'].includes(last.code);
  return `${runStateText(last.state)}${known ? `: ${own(RUN_ENDS, last.code) ?? plainCode(last.code)}` : ''}${last.run_id ? ` (run ${last.run_id})` : ''}`;
}

export function agentHarnessCode(agent) {
  return agentField(agent, 'harness_code') ?? agentField(agent, 'last_run_outcome')?.harness_code ?? null;
}

export function waitingCampaignRows(agent) {
  const waits = agentField(agent, 'waiting_campaigns');
  return (Array.isArray(waits) ? waits : []).map(item => {
    if (!item || typeof item !== 'object') return [shown(item), 'not recorded', 'not recorded', 'not recorded'];
    return [shown(item.campaign_id), shown(item.run_id), shown(item.until), moment(item.deadline_at)];
  });
}

/** Host times are epoch seconds; control-plane times are already ISO text. */
export function moment(value) {
  if (typeof value !== 'number') return shown(value);
  const date = new Date(value * 1000);
  return Number.isFinite(date.getTime()) ? date.toISOString() : 'not recorded';
}

export function agentRows(agent) {
  const applied = agentField(agent, 'directives')?.involvement_level;
  const spent = value => (typeof value === 'number' ? cents(value) : 'unknown');
  return [['Reported state', runStateText(agentField(agent, 'state'))], ['Paused', agent.paused ? 'yes' : 'no'],
    ['Project kill', agent.killed ? 'active' : 'no'], ['Last report', shown(agent.reported_at)],
    ['Host principal', shown(agent.host_principal_id)], ['Bound host', shown(agent.bound_host_principal_id)],
    ['Current run', shown(agentField(agent, 'current_run'))], ['Last run outcome', lastRunText(agent)],
    ['Last run cut short because', harnessText(agentHarnessCode(agent))],
    ['Level the host last applied', applied ? levelName(applied) : 'not reported'],
    ['Model spend today', spent(agentField(agent, 'model_cents_today'))], ['Compute spend today', spent(agentField(agent, 'compute_cents_today'))],
    ['Open proposals', shown(agentField(agent, 'open_proposals'))], ['Waiting questions', agentField(agent, 'waiting_questions')?.length ?? 0],
    ['Waiting campaigns', waitingCampaignRows(agent).length], ['Messages not yet read', shown(agent.messages_not_yet_read)],
    ['Watchdog', shown(agentField(agent, 'watchdog'))]];
}

/** Which command key a pause, resume or stop uses. All three share one count per agent: a pause after
 * a resume is a new decision, never a replay of the pause before it. An unanswered request keeps its
 * key, so repeating it is safe, until a read shows that a different control came after it. A stop is
 * different: it covers only the runs open when it was recorded. Its old answer says nothing about newer
 * runs and a second stop does no harm, so every attempt gets a new key, whatever can be read. */
export function createControlKeys() {
  const counts = new Map(); const pending = new Map();
  const count = (target) => counts.get(target) ?? 0;
  const lost = new Map(); // Stops that ended without an answer.
  /** End the key of this count. A late answer to an older one changes nothing. */
  const answered = (target, used) => {
    if (used < count(target)) return;
    counts.set(target, used + 1); pending.delete(target);
  };
  return {
    count, answered,
    /** The part of the command scope that tells this request from earlier ones. */
    attempt: (target, verb) => (verb === 'stop' ? `${count(target)}.${lost.get(target) ?? 0}` : `${count(target)}`),
    /** Call when a sent request ended without an answer. */
    failed(target, verb) { if (verb === 'stop') lost.set(target, (lost.get(target) ?? 0) + 1); },
    unanswered: (target, verb) => Boolean(pending.get(target)?.[verb]),
    /** Call before sending; `agent` is what the person saw. */
    sent(target, verb, agent) {
      if (verb === 'stop') return; // Never repeated under its key.
      const open = pending.get(target) ?? {};
      open[verb] ??= { before: agent?.last_control, applied: false }; pending.set(target, open);
    },
    /** Call with every fresh read of the agent. */
    seen(target, agent) {
      const last = agent?.last_control;
      for (const [verb, was] of Object.entries(pending.get(target) ?? {})) {
        const replaced = was.before !== undefined && last && last.cursor !== was.before?.cursor && last.kind !== CONTROLS[verb].kind;
        // Older control planes report only the paused flag.
        const applied = Boolean(agent?.paused) === (verb === 'pause');
        if (replaced || (was.applied && !applied)) return answered(target, count(target));
        was.applied = applied;
      }
    },
    clear() { counts.clear(); pending.clear(); lost.clear(); },
  };
}
/** What to say after a control was recorded. A repeated pause or resume gets its first answer again, so only
 * the agent as read afterwards (null when it was not) shows whether the control still holds. */
export function controlNotice(verb, name, result, agent) {
  if (verb !== 'stop' && agent && Boolean(agent.paused) !== (verb === 'pause')) {
    return { error: true, text: `The ${verb} request for ${name} is recorded, but the agent is ${agent.paused ? 'still paused' : 'not paused'}: another request came after it. Request it again if you still want it.` };
  }
  const stopped = result?.runs_stop_requested;
  const runs = verb === 'stop' ? ` Stop requested for ${Array.isArray(stopped) ? stopped.length : 0} open run(s).` : '';
  return { error: false, text: `The ${verb} request for ${name} is recorded.${runs} ${agent ? '' : 'The agent could not be read again, so refresh to check it. '}The host's next report shows whether it acted.` };
}

/** The log route pages forward from a cursor, so a tail walks to the newest page and keeps
 * the last entries. `complete` is false when the page bound was reached first. */
export async function readTail(fetchPage, after = 0, { pages = TAIL_PAGES, keep = TAIL_ENTRIES } = {}) {
  let entries = []; let cursor = after;
  for (let page = 0; page < pages; page++) {
    const response = await fetchPage(cursor);
    if (!response) return null;
    if (!Array.isArray(response.entries) || !Number.isSafeInteger(response.next_after) || response.next_after < cursor) {
      throw new Error('The control plane did not return a usable agent log page.');
    }
    entries = [...entries, ...response.entries].slice(-keep);
    if (response.next_after === cursor) return { entries, cursor, complete: true };
    cursor = response.next_after;
  }
  return { entries, cursor, complete: false };
}

export function logLine(entry) {
  return [moment(entry.at), entry.run_id, entry.kind, entry.tool, entry.code && `[${entry.code}]`,
    entry.harness_code && `[${entry.harness_code}]`, entry.line].filter(Boolean).join(' ');
}

export function createAgentsView(tools) {
  const { api, $, element, recordFields, disclosure, guarded, command, notice, canMutate, scope, current, identity, watch } = tools;
  const isOwner = () => identity()?.role === 'human';
  const fence = createFence(() => canMutate() && isOwner());
  const reads = createReads({ scope, current });
  let selected = null; let control = null; let tail = null;
  // Completed sends per project, agent and text. The count is part of the command scope, so a
  // failed send retries under its key while a completed one never lends its key to a later
  // identical message, even when the reply arrived after the agent or project changed.
  const said = new Map();
  const controlled = createControlKeys();
  const targetOf = (started, name) => JSON.stringify([started.connectionId, started.project.id, name]);
  const levels = createInboxData(api);
  // What each list shows, so that a failed refresh can keep it and say that it is old.
  const listed = new Map();
  // Of the shown lists: the level lines not read yet, and the buttons that answer a question.
  let unread = []; let answers = [];

  const muted = text => element('p', text, 'muted');
  const act = (group, label, handler, mutation = true) => {
    const button = element('button', label); button.type = 'button';
    button.addEventListener('click', () => guarded(() => (mutation ? fence.run(button, handler) : handler())));
    return mutation ? fence.add(group, button) : button;
  };

  const show = (id, nodes) => { listed.set(id, nodes); $(id).replaceChildren(...nodes); };
  /** Read a list. A failed read is never shown as an empty list, and an older list is marked. */
  async function readList(id, what, read, load, stale) {
    try { return await load(); } catch (error) {
      if (read.live()) {
        const before = listed.get(id); stale();
        $(id).replaceChildren(element('p', before ? `Could not refresh ${what}. What is shown was read earlier and may be out of date.` : `Could not load ${what}. Refresh to retry.`, 'warning'), ...(before ?? []));
      }
      throw error;
    }
  }
  const waitNodes = agent => {
    const nodes = agentWaits(agent).map(wait => {
      const box = element('div', undefined, 'agent-wait');
      box.append(element('strong', wait.title), element('p', waitText(wait)), element('p', wait.next));
      return box;
    });
    const old = reportWarning(agent);
    return old ? [element('p', old, 'warning'), ...nodes] : nodes;
  };
  /** The effective level of one agent, or null when it could not be read. */
  async function readLevel(read, name) {
    try {
      const view = await levels.loadInvolvement(read.connectionId, read.project.id, { campaignId: null, agent: name });
      return view?.project_id === read.project.id && typeof view.effective_level === 'string' ? view : null;
    } catch { return null; }
  }
  async function showLevels(read, waiting) {
    for (let start = 0; start < waiting.length && read.live(); start += 4) {
      await Promise.all(waiting.slice(start, start + 4).map(async ([name, node]) => {
        const view = await readLevel(read, name);
        if (!read.live()) return;
        node.textContent = `Involvement: ${levelLine(view)}`; unread = unread.filter(item => item !== node);
      }));
    }
  }

  /** A read-only card that sums up several reads. `id` names its nodes, `text` its fixed words, and
   * `merge`, `rowsOf` and `statusOf` come from its overview module. */
  function createOverview({ id, text, merge, rowsOf, statusOf }) {
    // The card as last read, or null, and its read that is still open, if any.
    let card = null; let open = null;
    const clear = (status = '') => { card = null; $(`${id}-rows`).replaceChildren(); $(`${id}-status`).textContent = status; };
    const show = (status = statusOf(card)) => {
      $(`${id}-status`).textContent = status;
      $(`${id}-rows`).replaceChildren(...rowsOf(card).map(row => {
        const node = element('article', undefined, 'card');
        node.append(element('h3', row.title), ...(row.warning ? [element('p', row.warning, 'warning')] : []), element('strong', row.value), ...row.details.map(muted));
        return node;
      }));
    };
    return {
      /** Ends an open read too, for a connection that may not read the card. */
      close() { reads.begin(id); clear(); },
      clear,
      /** For a Refresh that may fail before it reads this card again. Call it when the Refresh starts, and
       * the function it returns when it failed: that marks what the card shows as read earlier, unless the
       * card, the project or the connection changed meanwhile. It reads nothing and leaves an empty card alone. */
      marker() {
        const started = scope(); const shownThen = card;
        return () => {
          if (!shownThen || shownThen !== card || !current(started) || !isOwner()) return;
          card = merge(card, {});
          // A read that is still open ends with a status of its own.
          show(open?.live() ? text.refreshing : undefined);
        };
      },
      /** Read the card. Each part fails alone and the card says so, but one refused read clears all of
       * it. `parts` maps each part to its work. Work that sends several requests passes each one through
       * `ask`, so that a refusal counts at once and nothing more is sent once the answer is not needed. */
      async load(parts) {
        const read = reads.begin(id); const fresh = {}; let refused = false; let failure = null;
        open = read;
        $(`${id}-status`).textContent = card ? text.refreshing : text.reading;
        const failed = error => {
          failure ??= error;
          if (!read.live() || !autonomyRefusal(error)) return;
          refused = true; clear(text.refused);
        };
        const ask = async send => {
          if (!read.live() || refused) throw new Error('This read is no longer needed.');
          try { return await send(); } catch (error) { failed(error); throw error; }
        };
        await Promise.all(Object.entries(parts).map(async ([name, work]) => {
          try { fresh[name] = await work(read, ask); } catch (error) { failed(error); }
        }));
        if (!read.live()) return;
        open = null;
        if (!refused) { card = merge(card, fresh); show(); }
        // The card explains a failed read. A lost connection still has to reach the shell.
        if (failure && await Promise.resolve().then(() => api.status()).catch(() => undefined) === null) throw failure;
      },
    };
  }

  const autonomy = createOverview({ id: 'autonomy', text: AUTONOMY_TEXT, merge: mergeAutonomy, rowsOf: autonomyRows, statusOf: autonomyStatus });
  /** `hosted` is the reply that the agent list shows too, so the agents are read only once. */
  const loadAutonomy = hosted => autonomy.load({
    level: async ({ connectionId, project }) => summarizeLevel(await levels.loadInvolvement(connectionId, project.id, { campaignId: null, agent: null }), project.id),
    agents: async () => summarizePostures(await hosted),
    escalations: async ({ connectionId, project }, ask) => summarizeEscalations(await readInboxPages(cursor => ask(() =>
      levels.loadInbox(connectionId, project.id, { kind: null, includeSnoozed: false, cursor, limit: AUTONOMY_INBOX_PAGE }))), project.id),
    grants: async ({ connectionId, project }) => summarizeProjectGrants(await api.listProjectMcpGrants(connectionId, project.id, { status: 'active', offset: 0, limit: AUTONOMY_GRANTS })),
  });

  const memory = createOverview({ id: 'agent-memory', text: MEMORY_TEXT, merge: mergeMemory, rowsOf: memoryRows, statusOf: memoryStatus });
  const facts = async pending => { const result = await pending; if (result?.ok !== true) throw inboxError(result); return result.value; };
  const loadMemory = () => memory.load({
    memory: async ({ connectionId, project }, ask) => summarizeMemory(Object.fromEntries(await Promise.all(MEMORY_READS.map(async part =>
      [part, await ask(() => facts(api.agentMemoryCounts(connectionId, project.id, part)))])))),
    contexts: async ({ connectionId, project }, ask) => summarizeContexts(await readContextPages(page => ask(() => facts(api.agentContextFacts(connectionId, project.id, page))))),
  });

  /** Start one read of the agents, for the list, for the card and for the summary at the top of the project. */
  async function readHosted() {
    const { connectionId, project } = scope(); const pending = api.hostedAgents(connectionId, project.id);
    void watch?.('agents', pending);
    return pending;
  }

  async function loadAgents(hosted) {
    const read = reads.begin('agents');
    const response = await readList('agent-list', 'the agents', read, async () => {
      const reply = await hosted;
      if (!Array.isArray(reply?.agents)) throw new Error('The control plane did not return hosted agents.');
      return reply;
    }, () => { for (const node of unread) node.textContent = `Involvement: ${levelLine(null)}`; });
    if (!read.live()) return;
    const cards = []; const waiting = [];
    for (const agent of response.agents) {
      controlled.seen(targetOf(read, agent.agent), agent);
      const card = element('article', undefined, 'card');
      const code = agentHarnessCode(agent);
      const involvement = element('p', `Involvement: ${waiting.length < LEVELS_READ ? levelLine(undefined) : 'open the agent to read it'}`);
      if (waiting.length < LEVELS_READ) waiting.push([agent.agent, involvement]);
      card.append(element('span', agentTag(agent), 'tag'), element('h3', shown(agent.agent)), involvement, ...waitNodes(agent), muted(`Last report ${shown(agent.reported_at)}`));
      // Older control planes omit this from the list; the opened agent still shows it.
      if (agentField(agent, 'last_run_outcome')) card.append(element('p', `Last run: ${lastRunText(agent)}`));
      if (code) card.append(element('p', `Cut short: ${harnessText(code)}`));
      card.append(act('agents', 'Open agent', () => open(agent.agent), false));
      cards.push(card);
    }
    if (!cards.length) cards.push(muted('No hosted agent has reported or been addressed in this project.'));
    show('agent-list', cards); unread = waiting.map(([, node]) => node);
    void showLevels(read, waiting); // Each level reports its own failure in its card.
  }

  async function open(name) {
    const read = reads.begin('agent');
    if (selected !== name) { reads.begin('log'); tail = null; $('agent-log').replaceChildren(); $('agent-log-notes').replaceChildren(); $('agent-log-status').textContent = ''; $('agent-say-text').value = ''; $('agent-log-run').value = ''; }
    selected = name; $('agent-panel').hidden = false;
    let agent;
    try { agent = await api.hostedAgent(read.connectionId, read.project.id, name); } catch (error) {
      if (!read.live()) return;
      $('agent-detail').replaceChildren(muted('Could not load this agent. Refresh to retry.'));
      throw error;
    }
    if (!read.live()) return;
    if (agent?.agent !== name) throw new Error('The control plane returned a different agent.');
    controlled.seen(targetOf(read, name), agent);
    const involvement = element('p', `Involvement: ${levelLine(undefined)}`);
    renderAgent(agent, involvement);
    void showLevels(read, [[name, involvement]]);
    return agent;
  }

  function renderAgent(agent, involvement) {
    fence.reset('agent');
    $('agent-title').textContent = agent.agent;
    const waits = waitingCampaignRows(agent);
    const controls = element('div', undefined, 'decision-actions');
    for (const verb of [agent.paused ? 'resume' : 'pause', 'stop']) controls.append(act('agent', CONTROLS[verb].title, async () => openControl(agent, verb)));
    $('agent-detail').replaceChildren(element('span', agentTag(agent), 'tag'), involvement, ...waitNodes(agent), recordFields(agentRows(agent)), controls);
    if (waits.length) $('agent-detail').append(table(element, 'Waiting for campaigns', ['Campaign', 'Run', 'Until', 'Deadline'], waits));
    if (agent.last_reply) $('agent-detail').append(element('h4', 'Last reply'), element('p', shown(agent.last_reply), 'agent-text'));
    if (Array.isArray(agent.actions) && agent.actions.length) {
      const list = element('ul'); for (const line of agent.actions) list.append(element('li', shown(line)));
      $('agent-detail').append(disclosure('Actions the host reported', list));
    }
    $('agent-detail').append(disclosure('Full reported status', element('pre', JSON.stringify(agent.status ?? null, null, 2))), muted(shown(agent.boundary)));
  }

  async function loadQuestions() {
    const read = reads.begin('questions');
    const response = await readList('agent-questions', 'the open questions', read, async () => {
      const reply = await api.agentQuestions(read.connectionId, read.project.id);
      if (!Array.isArray(reply?.questions)) throw new Error('The control plane did not return agent questions.');
      return reply;
    }, () => { fence.reset('questions'); for (const button of answers) button.disabled = true; });
    if (!read.live()) return;
    fence.reset('questions'); answers = []; const cards = [];
    for (const item of response.questions) {
      const card = element('article', undefined, 'card');
      const label = element('label', 'Your answer'); const input = element('textarea');
      input.rows = 3; input.maxLength = 8000; label.append(input);
      card.append(element('p', shown(item.question), 'agent-text'), muted(`Run ${shown(item.run_id)} · question ${shown(item.question_id)} · asked ${shown(item.recorded_at)}`));
      for (const option of Array.isArray(item.options) ? item.options : []) {
        const choose = element('button', `Use: ${shown(option)}`); choose.type = 'button';
        choose.addEventListener('click', () => { input.value = String(option); }); card.append(choose);
      }
      answers.push(act('questions', 'Record answer', () => answer(item, input, read)));
      card.append(label, answers.at(-1));
      cards.push(card);
    }
    show('agent-questions', cards.length ? cards : [muted('No open questions.')]);
  }

  async function answer(item, input, read) {
    const text = input.value.trim();
    if (current(read) && !read.live()) throw new Error('These questions were read earlier. Refresh, then answer.');
    if (!text) throw new Error('Write an answer first.');
    const body = { answer: text };
    await command(`answerAgentQuestion:${read.project.id}:${item.run_id}:${item.question_id}`, body,
      (id, key) => api.answerAgentQuestion(id, read.project.id, item.run_id, item.question_id, body, key), read.live);
    if (!current(read)) return;
    await loadQuestions();
    if (current(read)) notice('Answer recorded. It is information for the agent, not an approval.');
  }

  async function say() {
    const started = scope(); const name = selected; const text = $('agent-say-text').value.trim();
    if (!name) throw new Error('Open an agent first.');
    if (!text) throw new Error('Write a message first.');
    const body = { text }; const live = () => current(started) && selected === name;
    const message = JSON.stringify([started.project.id, name, text]); const count = said.get(message) ?? 0;
    const result = await command(`sayToAgent:${started.project.id}:${name}:${count}`, body, async (id, key) => {
      const reply = await api.sayToAgent(id, started.project.id, name, body, key);
      said.set(message, Math.max(said.get(message) ?? 0, count + 1));
      return reply;
    }, live);
    if (!live()) return;
    $('agent-say-text').value = ''; await open(name);
    if (live()) notice(`Message ${shown(result?.message_id)} recorded for ${name}. It grants and approves nothing.`);
  }

  function openControl(agent, verb) {
    const name = agent.agent;
    control = { ...reads.begin('control'), name, verb, agent };
    $('agent-control-heading').textContent = `${CONTROLS[verb].title}: ${name}`;
    $('agent-control-effect').textContent = CONTROLS[verb].effect;
    $('agent-control-submit').textContent = CONTROLS[verb].submit;
    $('agent-control-reason').value = ''; fence.apply(); $('agent-control-dialog').showModal();
  }

  async function submitControl() {
    const request = control; const reason = $('agent-control-reason').value.trim();
    if (!request?.live()) throw new Error('This request is no longer current. Open it again.');
    if (!reason) throw new Error('Give a reason.');
    const body = { reason }; const { method } = CONTROLS[request.verb];
    const target = targetOf(request, request.name);
    if (controlled.unanswered(target, request.verb)) {
      // Someone may have changed the control since the lost reply. Without this read the old key is
      // still safe, and the read after the command tells whether it had an effect.
      const now = await api.hostedAgent(request.connectionId, request.project.id, request.name).catch(() => null);
      if (now?.agent === request.name) controlled.seen(target, now);
    }
    const count = controlled.count(target);
    const result = await command(`${method}:${request.project.id}:${request.name}:${controlled.attempt(target, request.verb)}`, body, async (id, key) => {
      controlled.sent(target, request.verb, request.agent);
      let reply;
      try { reply = await api[method](id, request.project.id, request.name, body, key); } catch (error) { controlled.failed(target, request.verb); throw error; }
      controlled.answered(target, count);
      return reply;
    }, request.live);
    if (!request.live()) return;
    control = null; $('agent-control-dialog').close();
    // The command is recorded: a failed refresh is part of the message, not a failed command.
    const hosted = readHosted();
    void loadAutonomy(hosted).catch(() => {}); // The card reports its own failure.
    const [, now] = await Promise.allSettled([loadAgents(hosted), open(request.name)]);
    const { text, error } = controlNotice(request.verb, request.name, result, now.value);
    if (current(request)) notice(text, { error });
  }

  async function loadLog(fresh = true) {
    const name = selected; const read = reads.begin('log');
    if (!name) throw new Error('Open an agent first.');
    if (fresh) { tail = null; $('agent-log').replaceChildren(); $('agent-log-notes').replaceChildren(); }
    const runId = tail ? tail.runId : $('agent-log-run').value.trim() || null;
    $('agent-log-status').textContent = 'Reading the log…';
    let next;
    try {
      next = await readTail(async after => {
        const page = await api.agentLog(read.connectionId, read.project.id, name, { after, runId, limit: 200 });
        return read.live() ? page : null;
      }, tail?.cursor ?? 0);
    } catch (error) {
      if (read.live()) $('agent-log-status').textContent = 'Could not read the log. Refresh to retry.';
      throw error;
    }
    if (!next || !read.live()) return;
    tail = { runId, cursor: next.cursor, entries: [...(tail?.entries ?? []), ...next.entries].slice(-TAIL_ENTRIES) };
    $('agent-log').replaceChildren(...tail.entries.map(entry => element('div', logLine(entry))));
    $('agent-log-notes').replaceChildren(...logNotes(tail.entries).map(note => element('p', note, 'warning')));
    $('agent-log').scrollTop = $('agent-log').scrollHeight ?? 0;
    const count = tail.entries.length ? `Showing the last ${tail.entries.length} entries read (at most ${TAIL_ENTRIES}).` : 'No log entries.';
    $('agent-log-status').textContent = `${count} ${next.complete ? 'This is the end of the reported log.' : 'More entries remain; load newer entries to continue.'}`;
    $('agent-log-newer').hidden = false;
  }

  fence.add('panel', $('agent-say-submit')); fence.add('panel', $('agent-control-submit'));
  $('agent-say-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => fence.run($('agent-say-submit'), say)); });
  $('agent-control-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => fence.run($('agent-control-submit'), submitControl)); });
  $('agent-log-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => loadLog()); });
  $('agent-log-newer').addEventListener('click', () => guarded(() => loadLog(!tail)));

  return {
    async load() {
      // These routes refuse every non-owner, and a refusal ends the desktop connection.
      $('agents-owner-only').hidden = isOwner(); $('agents-content').hidden = !isOwner();
      if (!isOwner()) { autonomy.close(); memory.close(); return; }
      const hosted = readHosted();
      const results = await Promise.allSettled([loadAgents(hosted), loadQuestions(), ...(selected ? [open(selected)] : []), loadAutonomy(hosted), loadMemory()]);
      const failed = results.find(result => result.status === 'rejected');
      if (failed) throw failed.reason;
    },
    clear({ keepSelection = false } = {}) {
      reads.cancel(); control = tail = null;
      if (!keepSelection) selected = null;
      fence.reset('agent'); fence.reset('questions');
      listed.clear(); unread = []; answers = []; autonomy.clear(); memory.clear();
      for (const id of ['agent-list', 'agent-questions', 'agent-detail', 'agent-log', 'agent-log-notes']) $(id).replaceChildren();
      for (const id of ['agent-say-form', 'agent-log-form', 'agent-control-form']) $(id).reset();
      $('agent-control-dialog').close(); $('agent-log-status').textContent = '';
      $('agent-panel').hidden = !selected; $('agent-log-newer').hidden = true;
    },
    availability: fence.apply,
    /** Marks both overview cards as old after a failed Refresh; see `marker`. */
    overviewMarker() { const marks = [autonomy.marker(), memory.marker()]; return () => { for (const mark of marks) mark(); }; },
  };
}
