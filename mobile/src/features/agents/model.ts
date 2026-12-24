import type { AgentLogEntry, AgentLogPage, HostedAgent } from '../../api/types';
import { UserError } from '../../core/errors';
import { cents, shown } from '../../core/format';

/** Ports of the pure functions in desktop/agents.mjs. Agent text is untrusted data. */
export const TAIL_ENTRIES = 300;
const TAIL_PAGES = 25;
const HARNESS: Record<string, string> = {
  harness_stuck: 'the loop guard stopped a stuck run',
  harness_budget: 'a loop budget ended the run',
  control_unreachable: 'the agent host could not reach the control plane',
};
export type AgentVerb = 'pause' | 'resume' | 'stop';
export const CONTROLS: Record<AgentVerb, { method: 'pauseAgent' | 'resumeAgent' | 'stopAgent'; title: string; submit: string; effect: string }> = {
  pause: { method: 'pauseAgent', title: 'Pause agent', submit: 'Request pause', effect: 'No new run or resume starts while the agent is paused. An open run is not stopped.' },
  resume: { method: 'resumeAgent', title: 'Resume agent', submit: 'Request resume', effect: 'Clears the pause flag so the host may start runs again. It does not clear a project kill.' },
  stop: { method: 'stopAgent', title: 'Stop open runs', submit: 'Request stop', effect: 'Asks the host to stop the runs it last reported as open. It does not pause the agent or cancel its campaigns.' },
};
type Agent = Partial<HostedAgent> | null | undefined;
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Loose = any;

/** A status field from the owner summary, else from the host's raw report, else null. */
export function agentField(agent: Agent, name: string): Loose { return agent?.[name] ?? agent?.status?.[name] ?? null; }

export function harnessText(code: unknown): string {
  if (!code) return 'none reported';
  const text = HARNESS[String(code)];
  return text ? `${code}: ${text}` : shown(code);
}
export function lastRunText(agent: Agent): string {
  const last = agentField(agent, 'last_run_outcome');
  if (!last) return 'none reported';
  if (typeof last !== 'object') return shown(last);
  return [last.run_id, last.state, last.code].filter(Boolean).join(' · ') || 'none reported';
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
  const spent = (value: unknown) => (typeof value === 'number' ? cents(value) : 'unknown');
  return [['Reported state', shown(agentField(agent, 'state'))], ['Paused', agent.paused ? 'yes' : 'no'],
    ['Project kill', agent.killed ? 'active' : 'no'], ['Last report', shown(agent.reported_at)],
    ['Host principal', shown(agent.host_principal_id)], ['Bound host', shown(agent.bound_host_principal_id)],
    ['Current run', shown(agentField(agent, 'current_run'))], ['Last run outcome', lastRunText(agent)],
    ['Harness code', harnessText(agentHarnessCode(agent))],
    ['Model spend today', spent(agentField(agent, 'model_cents_today'))], ['Compute spend today', spent(agentField(agent, 'compute_cents_today'))],
    ['Open proposals', shown(agentField(agent, 'open_proposals'))], ['Waiting questions', agentField(agent, 'waiting_questions')?.length ?? 0],
    ['Waiting campaigns', waitingCampaignRows(agent).length], ['Messages not yet read', shown(agent.messages_not_yet_read)],
    ['Watchdog', shown(agentField(agent, 'watchdog'))]];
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
