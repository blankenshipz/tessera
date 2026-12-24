import type { AgentQuestion, HostedAgent } from '../../api/types';
import { UserError } from '../../core/errors';
import { shown } from '../../core/format';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import { CONTROLS, readTail, TAIL_ENTRIES, type AgentVerb, type Tail } from './model';

export interface LogState extends Tail { agent: string; runId: string | null }

export function createAgentsController(ws: Workspace) {
  const { session } = ws;
  const agents = createPagedList<HostedAgent>(ws, 'hosted agent', { pageSize: 200, paged: false,
    fetch: async (_page, signal) => (await session.apiFor(signal).hostedAgents(requireProject(ws).id)).agents });
  const questions = createPagedList<AgentQuestion>(ws, 'agent question', { pageSize: 200, paged: false,
    fetch: async (_page, signal) => (await session.apiFor(signal).agentQuestions(requireProject(ws).id)).questions });
  const detail = createRecord<HostedAgent>(ws, 'agent');
  const log = createStore<LogState | null>(null);
  // Completed sends per project, agent and text. The count is part of the command scope, so a
  // failed send retries under its key while a later identical message gets a new one.
  const said = new Map<string, number>();
  ws.onClear(() => log.set(null));
  ws.onClear(() => said.clear(), 'session');

  /** These routes refuse every non-owner, so they are never called for one. */
  const requireOwner = () => { if (!ws.isHuman()) throw new UserError('Hosted agents are shown to a person only.'); };

  async function open(name: string, signal?: AbortSignal) {
    requireOwner();
    const project = requireProject(ws);
    if (detail.state.get().value?.agent !== name) detail.clear();
    await detail.load(() => session.apiFor(signal).hostedAgent(project.id, name), agent => agent.agent === name);
  }

  async function answer(item: AgentQuestion, text: string): Promise<boolean> {
    requireOwner();
    const project = requireProject(ws);
    const { run_id: run, question_id: question } = item;
    if (!text.trim()) throw new UserError('Write an answer first.');
    if (!run || !question) throw new UserError('This question has no usable identifier.');
    const body = { answer: text.trim() };
    const { live } = await ws.command(`answerAgentQuestion:${project.id}:${run}:${question}`, body,
      key => ws.api.answerAgentQuestion(project.id, run, question, body, key));
    if (!live) return false;
    ws.say('Answer recorded. It is information for the agent, not an approval.');
    await questions.refresh().catch(() => {});
    return true;
  }

  async function say(name: string, input: string): Promise<boolean> {
    requireOwner();
    const project = requireProject(ws);
    const text = input.trim();
    if (!text) throw new UserError('Write a message first.');
    const body = { text };
    const message = JSON.stringify([project.id, name, text]);
    const count = said.get(message) ?? 0;
    const { result, live } = await ws.command(`sayToAgent:${project.id}:${name}:${count}`, body, async key => {
      const reply = await ws.api.sayToAgent(project.id, name, body, key);
      said.set(message, count + 1);
      return reply;
    });
    if (!live) return false;
    ws.say(`Message ${shown(result?.message_id)} recorded for ${name}. It grants and approves nothing.`);
    await open(name).catch(() => {});
    return true;
  }

  function controlForm(name: string, verb: AgentVerb): FormSpec {
    requireOwner();
    const project = requireProject(ws);
    const read = ws.reads.begin('control');
    const { method, title, submit, effect } = CONTROLS[verb];
    return { title: `${title}: ${name}`, submit, effect: [effect],
      fields: [{ name: 'reason', label: 'Reason', kind: 'text', required: true, maxLength: 200 }],
      async onSubmit(values) {
        if (!read.live()) throw new UserError(STALE_REVIEW);
        const reason = (values.reason ?? '').trim();
        if (!reason) throw new UserError('Give a reason.');
        const body = { reason };
        const { result, live } = await ws.command(`${method}:${project.id}:${name}`, body, key => ws.api[method](project.id, name, body, key), read);
        if (!live) return;
        const stopped = result?.runs_stop_requested;
        const runs = verb === 'stop' ? ` Stop requested for ${Array.isArray(stopped) ? stopped.length : 0} open run(s).` : '';
        ws.say(`The ${verb} request for ${name} is recorded.${runs} The host's next report shows whether it acted.`);
        await Promise.allSettled([agents.refresh(), open(name)]);
      } };
  }

  /** `fresh` starts again; otherwise only entries after the last cursor are read. */
  async function loadLog(name: string, { fresh = false, runId = null, signal }: { fresh?: boolean; runId?: string | null; signal?: AbortSignal | undefined } = {}) {
    requireOwner();
    const project = requireProject(ws);
    const previous = !fresh && log.get()?.agent === name ? log.get() : null;
    const run = previous ? previous.runId : runId;
    const read = ws.reads.begin('log');
    if (!previous) log.set(null);
    const next = await readTail(async after => {
      const page = await session.apiFor(signal).agentLog(project.id, name, { after, runId: run, limit: 200 });
      return read.live() ? page : null;
    }, previous?.cursor ?? 0);
    if (!next || !read.live()) return;
    log.set({ agent: name, runId: run, cursor: next.cursor, complete: next.complete, entries: [...(previous?.entries ?? []), ...next.entries].slice(-TAIL_ENTRIES) });
  }

  return { agents, questions, detail: detail.state, log, open, answer, say, controlForm, loadLog,
    load: async (signal?: AbortSignal) => {
      requireOwner();
      const results = await Promise.allSettled([agents.refresh(signal), questions.refresh(signal)]);
      for (const result of results) if (result.status === 'rejected') throw result.reason;
    } };
}
