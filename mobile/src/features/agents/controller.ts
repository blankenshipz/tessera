import type { AgentQuestion, HostedAgent } from '../../api/types';
import { ApiError, isKind, MESSAGES, UserError } from '../../core/errors';
import { shown } from '../../core/format';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import { mcpAccess } from '../connectors/model';
import type { InboxPage, Involvement } from '../inbox/model';
import { AUTONOMY_GRANTS, AUTONOMY_INBOX_PAGE, autonomyRefusal, mergeAutonomy, readInboxPages, summarizeEscalations, summarizeLevel, summarizePostures, summarizeProjectGrants, type AutonomyAnswers, type AutonomyCard, type OverviewState } from './autonomy';
import { MEMORY_READS, mergeMemory, readContextPages, summarizeContexts, summarizeMemory, type MemoryAnswers, type MemoryCard } from './memory';
import { controlNotice, CONTROLS, createControlKeys, LEVELS_READ, readTail, TAIL_ENTRIES, type AgentVerb, type Tail } from './model';

export interface LogState extends Tail { agent: string; runId: string | null }

export function createAgentsController(ws: Workspace, now: () => number) {
  const { session } = ws;
  /** The list and the autonomy card load together, so they share the one request that is on its way. */
  const asked = new WeakMap<AbortSignal, { project: string; reply: Promise<{ agents?: HostedAgent[] }> }>();
  const readHosted = (project: string, signal?: AbortSignal) => {
    const open = signal && asked.get(signal);
    if (open && open.project === project) return open.reply;
    const reply = session.apiFor(signal).hostedAgents(project);
    if (signal) {
      asked.set(signal, { project, reply });
      const settled = () => { asked.delete(signal); };
      reply.then(settled, settled);
    }
    return reply;
  };
  const agents = createPagedList<HostedAgent>(ws, 'hosted agent', { pageSize: 200, paged: false,
    fetch: async (_page, signal) => {
      const project = requireProject(ws); const found = (await readHosted(project.id, signal)).agents;
      if (Array.isArray(found)) for (const agent of found) controlled.seen(targetOf(project.id, agent?.agent), agent);
      return found;
    } });
  const questions = createPagedList<AgentQuestion>(ws, 'agent question', { pageSize: 200, paged: false,
    fetch: async (_page, signal) => (await session.apiFor(signal).agentQuestions(requireProject(ws).id)).questions });
  const detail = createRecord<HostedAgent>(ws, 'agent');
  const log = createStore<LogState | null>(null);
  // Completed sends per project, agent and text. The count is part of the command scope, so a
  // failed send retries under its key while a later identical message gets a new one.
  const said = new Map<string, number>();
  const controlled = createControlKeys();
  /** Agents with a stop on its way. A sheet can be closed and opened again before the answer. */
  const stopping = new Set<string>();
  const targetOf = (project: string, name: string) => JSON.stringify([project, name]);
  /** The effective level per agent; null when it could not be read, missing before the first read. */
  const levels = createStore<ReadonlyMap<string, Involvement | null>>(new Map());
  ws.onClear(() => { log.set(null); levels.set(new Map()); });
  ws.onClear(() => { said.clear(); controlled.clear(); }, 'session');

  /** These routes refuse every non-owner, so they are never called for one. */
  const requireOwner = () => { if (!ws.isHuman()) throw new UserError('Hosted agents are shown to a person only.'); };

  /** Read the levels of these agents. A failure is shown at its agent and fails nothing else. */
  async function loadLevels(names: string[], signal?: AbortSignal) {
    // One scope for all batches: a later one must not start in another project.
    const project = requireProject(ws); const scope = ws.scope();
    for (let start = 0; start < names.length && ws.current(scope) && !signal?.aborted; start += 4) {
      await Promise.all(names.slice(start, start + 4).map(async name => {
        const read = ws.reads.begin(`agent-level:${name}`); let view: Involvement | null = null;
        try {
          const found = await session.apiFor(signal).involvement<Involvement>(project.id, { campaignId: null, agent: name });
          if (found?.project_id === project.id && typeof found.effective_level === 'string') view = found;
        } catch (error) { if (isKind(error, 'stale')) return; }
        if (read.live()) levels.set(previous => new Map(previous).set(name, view));
      }));
    }
  }

  /** Read one agent as it is now, for its controls. */
  async function readAgent(project: string, name: string, signal?: AbortSignal) {
    const agent = await session.apiFor(signal).hostedAgent(project, name);
    if (agent?.agent === name) controlled.seen(targetOf(project, name), agent);
    return agent;
  }

  /** The agent as read, or null when a newer read replaced this one. */
  async function open(name: string, signal?: AbortSignal): Promise<HostedAgent | null> {
    requireOwner();
    const project = requireProject(ws);
    if (detail.state.get().value?.agent !== name) detail.clear();
    const [agent] = await Promise.all([detail.load(() => readAgent(project.id, name, signal), found => found.agent === name), loadLevels([name], signal)]);
    return agent;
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
      said.set(message, Math.max(said.get(message) ?? 0, count + 1));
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
    const reviewed = detail.state.get().value; const shownAgent = reviewed?.agent === name ? reviewed : null;
    return { title: `${title}: ${name}`, submit, effect: [effect],
      fields: [{ name: 'reason', label: 'Reason', kind: 'text', required: true, maxLength: 200 }],
      async onSubmit(values) {
        if (!read.live()) throw new UserError(STALE_REVIEW);
        const reason = (values.reason ?? '').trim();
        if (!reason) throw new UserError('Give a reason.');
        const body = { reason };
        const target = targetOf(project.id, name);
        if (verb === 'stop' && stopping.has(target)) throw new UserError(`A stop request for ${name} is still being sent. Wait for its answer, then try again.`);
        // Someone may have changed the control since the lost reply. Without this read the old key is
        // still safe, and the read after the command tells whether it had an effect.
        if (controlled.unanswered(target, verb)) await readAgent(project.id, name).catch(() => {});
        const count = controlled.count(target);
        const { result, live } = await ws.command(`${method}:${project.id}:${name}:${controlled.attempt(target, verb)}`, body, async key => {
          controlled.sent(target, verb, shownAgent);
          if (verb === 'stop') stopping.add(target);
          let reply;
          try { reply = await ws.api[method](project.id, name, body, key); } catch (error) { controlled.failed(target, verb); throw error; } finally { if (verb === 'stop') stopping.delete(target); }
          controlled.answered(target, count);
          return reply;
        }, read);
        if (!live) return;
        // The command is recorded: a failed refresh is part of the message, not a failed command.
        const [now] = await Promise.allSettled([open(name), agents.refresh()]);
        if (read.live()) ws.notice.set(controlNotice(verb, name, result, now.status === 'fulfilled' ? now.value : null));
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

  return { agents, questions, autonomy: createAutonomy(ws, readHosted, now), memory: createMemory(ws), detail: detail.state, log, levels, open, answer, say, controlForm, loadLog,
    load: async (signal?: AbortSignal) => {
      requireOwner();
      const results = await Promise.allSettled([agents.refresh(signal), questions.refresh(signal)]);
      for (const result of results) if (result.status === 'rejected') throw result.reason;
      await loadLevels(agents.state.get().items.slice(0, LEVELS_READ).map(item => item.agent), signal);
    } };
}

type Api = ReturnType<Workspace['session']['apiFor']>;
/** What one read hands to the work of its parts. Work that sends several requests passes each one through
 * `ask`, so that a refusal or a cancel counts at once and nothing more is sent once the answer is not needed. */
interface OverviewRead<Given> { given: Given | undefined; project: string; api: Api; signal: AbortSignal | undefined; ask: <R>(send: () => Promise<R>) => Promise<R> }

/** The work of each part that this identity may read. */
export type OverviewParts<Answers> = { [P in keyof Answers]?: () => Promise<NonNullable<Answers[P]>> };

/** A read-only card that sums up several reads of the selected project. Its failures are shown on the card itself.
 * `given`: replies that the screen asked for anyway. */
export function createOverview<Answers extends object, Card, Given = undefined>(ws: Workspace, { id, blank, merge, parts,
  // The owner or an enrolled person. The routes behind most cards refuse everyone else.
  allowed = () => mcpAccess(ws.identity()) !== null }: {
  id: string; blank: () => Answers; merge: (previous: Card | null, answers: Answers) => Card; allowed?: () => boolean;
  parts: (read: OverviewRead<Given>) => OverviewParts<Answers>;
}) {
  const START: OverviewState<Card> = { card: null, refused: false, revisit: false };
  const state = createStore<OverviewState<Card>>(START);
  ws.onClear(() => state.set(START));
  return { state, allowed,
    /** Each part fails alone and the card says so, but one refused read clears all of it at once. A newer
     * read, another project or a closed screen ends this one. A read that is cancelled, as when the app goes to
     * the background, changes nothing, not even with the parts that did answer: the card never mixes two
     * reads. Only a refusal that arrived before the cancel still counts. The status changes only once a read
     * has ended, so polling does not make the card flicker. */
    async load(signal?: AbortSignal, given?: Given): Promise<void> {
      if (!allowed()) return;
      const project = requireProject(ws).id; const read = ws.reads.begin(id); const api = ws.session.apiFor(signal);
      const answers = blank(); let refused = false; let cancelled = false;
      const failed = (error: unknown) => {
        if (isKind(error, 'stale')) { cancelled = true; return; }
        if (!read.live() || !autonomyRefusal(error)) return;
        refused = true; state.set({ card: null, refused: true, revisit: false });
      };
      const ask = async <R>(send: () => Promise<R>): Promise<R> => {
        if (!read.live() || refused) throw new ApiError('stale', MESSAGES.cancelled);
        try { return await send(); } catch (error) { failed(error); throw error; }
      };
      const works = parts({ given, project, api, signal, ask });
      const part = async <P extends keyof Answers>(name: P): Promise<void> => {
        try { answers[name] = await works[name]!(); } catch (error) { failed(error); }
      };
      await Promise.all((Object.keys(works) as (keyof Answers)[]).map(part));
      if (!read.live() || refused || cancelled || signal?.aborted) return;
      state.set(before => ({ card: merge(before.card, answers), refused: false, revisit: false }));
    },
    /** Another read showed that this identity may not see the data. This also ends a read that is under way. */
    refuse(): void { ws.reads.cancel(id); state.set({ card: null, refused: true, revisit: false }); },
    /** The screen was closed. What was read stays for the next visit, marked as read earlier until it is confirmed. */
    leave(): void {
      ws.reads.cancel(id);
      state.set(before => ({ ...before, revisit: before.card !== null }));
    } };
}

/** The "Autonomy & guardrails" card. */
const createAutonomy = (ws: Workspace, readHosted: (project: string, signal?: AbortSignal) => Promise<unknown>, now: () => number) =>
  createOverview<AutonomyAnswers, AutonomyCard>(ws, { id: 'autonomy', merge: mergeAutonomy,
    blank: () => ({ level: null, agents: null, escalations: null, grants: null }),
    parts: ({ project, api, signal, ask }) => ({
      level: async () => summarizeLevel(await api.involvement(project, { campaignId: null, agent: null }), project),
      agents: async () => summarizePostures(await readHosted(project, signal), now()),
      escalations: async () => summarizeEscalations(await readInboxPages(cursor => ask(() =>
        api.ownerInbox<InboxPage>(project, { kind: null, includeSnoozed: false, cursor, limit: AUTONOMY_INBOX_PAGE }))), project),
      grants: async () => summarizeProjectGrants(await api.listProjectMcpGrants(project, { status: 'active', offset: 0, limit: AUTONOMY_GRANTS }), now()),
    }) });

/** The "Memory & context stores" card. The API hands over counts, kinds and times only. */
const createMemory = (ws: Workspace) => createOverview<MemoryAnswers, MemoryCard>(ws, { id: 'agent-memory', merge: mergeMemory,
  blank: () => ({ memory: null, contexts: null }),
  parts: ({ project, api, ask }) => ({
    memory: async () => {
      // Every reply is awaited, even after a failure, so a cancel of a later one still counts for this read.
      const replies = await Promise.allSettled(MEMORY_READS.map(async half => [half, await ask(() => api.agentMemoryCounts(project, half))] as const));
      return summarizeMemory(Object.fromEntries(replies.map(reply => { if (reply.status === 'rejected') throw reply.reason; return reply.value; })));
    },
    contexts: async () => summarizeContexts(await readContextPages(page => ask(() => api.agentContextFacts(project, page)))),
  }) });
