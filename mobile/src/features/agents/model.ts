import type { AgentLogEntry, AgentLogPage, HostedAgent } from '../../api/types';
import { UserError } from '../../core/errors';
import { cents, plainCode, shown } from '../../core/format';
import { levelName } from '../inbox/model';

/** Ports of the pure functions in desktop/agents.mjs. Agent text is untrusted data. */
export const TAIL_ENTRIES = 300;
const TAIL_PAGES = 25;
/** A host reports at least once a minute; older than this, its report may be out of date. */
export const REPORT_STALE_MS = 3 * 60 * 1000;
/** Levels are read one agent at a time, so a long list reads only the first ones. */
export const LEVELS_READ = 12;
const HARNESS: Record<string, string> = {
  harness_stuck: 'the loop guard stopped a stuck run',
  harness_budget: 'a loop budget ended the run',
  control_unreachable: 'the agent host could not reach the control plane',
  provider_unavailable: 'the model provider kept failing',
};
const RUN_STATES: Record<string, string> = {
  idle: 'Idle', running: 'Working', waiting_owner: 'Waiting for your answer', waiting_campaign: 'Waiting for a campaign',
  waiting_outcome: 'Waiting: outcome of a sent request unknown', waiting_signals: 'Waiting: stop and pause signals unreadable',
  waiting_provider: 'Waiting for the model provider', waiting_ledger: 'Waiting for the spend ledger', paused: 'Paused',
  completed: 'Ended normally', failed: 'Failed', stopped: 'Stopped by a person or a safety limit', killed: 'Ended by the project kill',
  step_limit: 'Reached its step limit', budget_exhausted: 'Reached a spending limit',
  tick_failed: 'Host error', profile_refused: 'Not started: profile refused', toolset_refused: 'Not started: tools refused',
};
/** Why an agent does not go on, and what is safe to do. Most urgent first. */
const WAITS: Record<string, [title: string, why: string, next: string]> = {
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
const RUN_ENDS: Record<string, string> = {
  answer_truncated: 'its answer was cut off', answer_empty: 'its answer had no text', answer_refused: 'the model refused to answer', no_progress: 'the same call kept giving the same result',
  stuck: 'several steps in a row brought nothing new', wall_clock: 'its time limit passed', provider_retries_exhausted: 'the model provider kept failing',
  spend_ledger_unavailable: 'the spend ledger did not answer', model_spend_unsettled: 'the cost of a model call could not be settled', run_quarantined: 'the host gave up on the run',
  signals_unavailable: 'stop and pause signals could not be read', model_call_failed: 'a model call failed', run_stopped: 'a person stopped it',
};
/** Refused or uncertain steps in a log, with what is safe to do. None of them may be forced. */
const LOG_NOTES: Record<string, string> = {
  tainted_run: 'A guardrail refused a step: this run read content from outside, so it may not change platform records itself. This is not an error and cannot be approved here. If you want the change, check it and make it yourself.',
  submission_outcome_unknown: 'A campaign was not submitted again: the same specification was already sent and may have created a campaign. Look for it in the campaign list before you do anything else.',
  tool_call_uncertain: 'An external tool call may have taken effect, and it is not sent again. Check the outside service before you ask for the same change.',
  outcome_unknown: 'At this point it was uncertain whether a request that can change something had taken effect. A later entry may settle it. Until one does, do not repeat the work: check the campaign list or the outside service first.',
  approval_required: 'An external tool call needs a person’s approval. Nothing was sent. Look at the pending tool approvals in the agents view.',
};
LOG_NOTES.outcome_unknown_needs_owner = LOG_NOTES.tool_call_uncertain!;
for (const code of ['commit_outcome_unknown', 'subtask_outcome_unknown']) LOG_NOTES[code] = LOG_NOTES.outcome_unknown!;
const own = (map: Record<string, string>, name: unknown): string | undefined => (typeof name === 'string' && Object.hasOwn(map, name) ? map[name] : undefined);
export type AgentVerb = 'pause' | 'resume' | 'stop';
export const CONTROLS: Record<AgentVerb, { method: 'pauseAgent' | 'resumeAgent' | 'stopAgent'; kind: string; title: string; submit: string; effect: string }> = {
  pause: { method: 'pauseAgent', kind: 'paused', title: 'Pause agent', submit: 'Request pause', effect: 'No new run or resume starts while the agent is paused. An open run is not stopped.' },
  resume: { method: 'resumeAgent', kind: 'resumed', title: 'Resume agent', submit: 'Request resume', effect: 'Clears the pause flag so the host may start runs again. It does not clear a project kill.' },
  stop: { method: 'stopAgent', kind: 'stop_requested', title: 'Stop open runs', submit: 'Request stop', effect: 'Asks the host to stop the runs it last reported as open. It does not pause the agent or cancel its campaigns.' },
};
type Agent = Partial<HostedAgent> | null | undefined;
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Loose = any;

/** A status field from the owner summary, else from the host's raw report, else null. */
export function agentField(agent: Agent, name: string): Loose { return agent?.[name] ?? agent?.status?.[name] ?? null; }

export function harnessText(code: unknown): string { return code ? own(HARNESS, code) ?? plainCode(code) : 'none reported'; }

export function runStateText(state: unknown): string { return state ? own(RUN_STATES, state) ?? plainCode(state) : 'Not reported'; }

/** The state for a list. The owner's own controls come first; they hold whatever the host reports. */
export function agentTag(agent: Agent): string {
  return agent?.killed ? 'Project kill active' : agent?.paused ? 'Paused' : runStateText(agentField(agent, 'state'));
}

export interface AgentWait { key: string; title: string; why: string; next: string; since: string | null; runs: number }
/** The states a run can be parked in, beside the owner's own pause. */
const PARKED: unknown[] = ['waiting_outcome', 'waiting_signals', 'waiting_provider', 'waiting_ledger', 'waiting_owner', 'waiting_campaign'];
/** Every parked run, or null when the host does not report them. An entry without a state this
 * client knows still counts: that run may wait for an unknown outcome. */
function parkedRuns(agent: Agent): Loose[] | null {
  const runs = agentField(agent, 'parked_runs');
  return Array.isArray(runs) ? runs.map(run => (run && typeof run === 'object' ? run : {})) : null;
}
/** Everything that keeps an agent from going on, most urgent first. A run can wait while another
 * one works, so the reported state alone is not enough. */
export function agentWaits(agent: Agent): AgentWait[] {
  const health = agentField(agent, 'health') ?? {}; const parked = parkedRuns(agent);
  const found = new Set<unknown>([agentField(agent, 'state'), health.state, health.code]); const since = new Map<string, string>(); const runs = new Map<string, number>();
  const park = (key: string, at: unknown) => {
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
    const [title, why, next] = WAITS[key]!;
    return { key, title, why, next, since: since.get(key) ?? null, runs: runs.get(key) ?? 1 };
  });
}
/** Why it waits, how many runs do and since when. */
export function waitText(wait: AgentWait): string {
  if (wait.runs > 1) return `${wait.why} ${wait.runs} runs wait like this${wait.since ? `, the first since ${wait.since}` : ''}.`;
  return `${wait.why}${wait.since ? ` Waiting since ${wait.since}.` : ''}`;
}

/** Why the reported state may be wrong now, or null. */
export function reportWarning(agent: Agent, now = Date.now()): string | null {
  if (!agent?.reported_at) return 'The host has not reported yet, so what this agent does is unknown.';
  const at = Date.parse(agent.reported_at);
  return now - at > REPORT_STALE_MS ? 'The host has not reported for more than 3 minutes. What is shown is its last report and may be out of date.' : null;
}

/** What the refused or uncertain steps among these log entries mean, each once. */
export function logNotes(entries: AgentLogEntry[]): string[] {
  return [...new Set(entries.map(entry => own(LOG_NOTES, entry?.code)).filter(note => note !== undefined))];
}

export function lastRunText(agent: Agent): string {
  const last = agentField(agent, 'last_run_outcome');
  if (!last) return 'none reported';
  if (typeof last !== 'object') return shown(last);
  if (!last.run_id && !last.state && !last.code) return 'none reported';
  const known = last.code && last.code !== last.state && !['budget_exceeded', 'killed'].includes(last.code);
  return `${runStateText(last.state)}${known ? `: ${own(RUN_ENDS, last.code) ?? plainCode(last.code)}` : ''}${last.run_id ? ` (run ${last.run_id})` : ''}`;
}

export function agentHarnessCode(agent: Agent): string | null {
  return agentField(agent, 'harness_code') ?? agentField(agent, 'last_run_outcome')?.harness_code ?? null;
}
/** Host times are epoch seconds; control-plane times are already ISO text. */
export function moment(value: unknown): string {
  if (typeof value !== 'number') return shown(value);
  const date = new Date(value * 1000);
  return Number.isFinite(date.getTime()) ? date.toISOString() : 'not recorded';
}
export function waitingCampaignRows(agent: Agent): string[][] {
  const waits = agentField(agent, 'waiting_campaigns');
  return (Array.isArray(waits) ? waits : []).map((item: Loose) => {
    if (!item || typeof item !== 'object') return [shown(item), 'not recorded', 'not recorded', 'not recorded'];
    return [shown(item.campaign_id), shown(item.run_id), shown(item.until), moment(item.deadline_at)];
  });
}
export function agentRows(agent: Partial<HostedAgent>): [string, unknown][] {
  const applied = agentField(agent, 'directives')?.involvement_level;
  const spent = (value: unknown) => (typeof value === 'number' ? cents(value) : 'unknown');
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
  const counts = new Map<string, number>(); const pending = new Map<string, Partial<Record<AgentVerb, { before: Loose; applied: boolean }>>>();
  const count = (target: string) => counts.get(target) ?? 0;
  const lost = new Map<string, number>(); // Stops that ended without an answer.
  /** End the key of this count. A late answer to an older one changes nothing. */
  const answered = (target: string, used: number) => {
    if (used < count(target)) return;
    counts.set(target, used + 1); pending.delete(target);
  };
  return {
    count, answered,
    /** The part of the command scope that tells this request from earlier ones. */
    attempt: (target: string, verb: AgentVerb) => (verb === 'stop' ? `${count(target)}.${lost.get(target) ?? 0}` : `${count(target)}`),
    /** Call when a sent request ended without an answer. */
    failed(target: string, verb: AgentVerb) { if (verb === 'stop') lost.set(target, (lost.get(target) ?? 0) + 1); },
    unanswered: (target: string, verb: AgentVerb) => Boolean(pending.get(target)?.[verb]),
    /** Call before sending; `agent` is what the person saw. */
    sent(target: string, verb: AgentVerb, agent: Agent) {
      if (verb === 'stop') return; // Never repeated under its key.
      const open = pending.get(target) ?? {};
      open[verb] ??= { before: agent?.last_control, applied: false }; pending.set(target, open);
    },
    /** Call with every fresh read of the agent. */
    seen(target: string, agent: Agent) {
      const last: Loose = agent?.last_control;
      for (const [verb, was] of Object.entries(pending.get(target) ?? {}) as [AgentVerb, { before: Loose; applied: boolean }][]) {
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
export function controlNotice(verb: AgentVerb, name: string, result: Loose, agent: Agent): { text: string; error: boolean } {
  if (verb !== 'stop' && agent && Boolean(agent.paused) !== (verb === 'pause')) {
    return { error: true, text: `The ${verb} request for ${name} is recorded, but the agent is ${agent.paused ? 'still paused' : 'not paused'}: another request came after it. Request it again if you still want it.` };
  }
  const stopped = result?.runs_stop_requested;
  const runs = verb === 'stop' ? ` Stop requested for ${Array.isArray(stopped) ? stopped.length : 0} open run(s).` : '';
  return { error: false, text: `The ${verb} request for ${name} is recorded.${runs} ${agent ? '' : 'The agent could not be read again, so refresh to check it. '}The host's next report shows whether it acted.` };
}

export interface Tail { entries: AgentLogEntry[]; cursor: number; complete: boolean }
/** The log route pages forward from a cursor, so a tail walks to the newest page and keeps
 * the last entries. `complete` is false when the page bound was reached first. */
export async function readTail(fetchPage: (after: number) => Promise<AgentLogPage | null>, after = 0,
  { pages = TAIL_PAGES, keep = TAIL_ENTRIES }: { pages?: number; keep?: number } = {}): Promise<Tail | null> {
  let entries: AgentLogEntry[] = []; let cursor = after;
  for (let page = 0; page < pages; page++) {
    const response = await fetchPage(cursor);
    if (!response) return null;
    const next = response.next_after;
    if (!Array.isArray(response.entries) || !Number.isSafeInteger(next) || next! < cursor) {
      throw new UserError('The control plane did not return a usable agent log page.');
    }
    entries = [...entries, ...response.entries].slice(-keep);
    if (next === cursor) return { entries, cursor, complete: true };
    cursor = next!;
  }
  return { entries, cursor, complete: false };
}
export function logLine(entry: AgentLogEntry): string {
  return [moment(entry.at), entry.run_id, entry.kind, entry.tool, entry.code && `[${entry.code}]`,
    entry.harness_code && `[${entry.harness_code}]`, entry.line].filter(Boolean).join(' ');
}
