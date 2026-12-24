import type { Delivery, Ledger, Message, Open, Thread } from '../../api/types';
import { isKind, UserError } from '../../core/errors';
import { isDigest, isRevision } from '../../core/format';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import {
  buildTurnBody, consumerAvailable, INTENTS, mergeEntries, safeProposal, toggleReference, validCoordinatorDesign, validHarnessBinding,
  type ContextReference, type CoordinatorMode, type WorkbenchEntry,
} from './model';

export interface Workbench { entries: WorkbenchEntry[]; revision: number; consumer: Open; offsets: { messages: number; proposals: number; turns: number; cursor: number }; more: boolean }

export function createConversationController(ws: Workspace) {
  const { session } = ws;
  const activeThread = createStore<Thread | null>(null);
  const threads = createPagedList<Thread>(ws, 'thread', { pageSize: 100, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).threads(requireProject(ws).id, page)).threads });
  const messages = createPagedList<Message>(ws, 'message', { pageSize: 100,
    fetch: async (page, signal) => (await session.apiFor(signal).messages(activeThread.get()?.id ?? '', page)).messages });
  const workbench = createRecord<Workbench>(ws, 'coordinator projection');
  const binding = createRecord<Open>(ws, 'harness binding');
  const context = createStore<ContextReference[]>([]);
  ws.onClear(() => { activeThread.set(null); context.set([]); });

  async function openThread(threadId: string, signal?: AbortSignal) {
    if (activeThread.get()?.id !== threadId) { messages.clear(); binding.clear(); }
    const find = () => threads.state.get().items.find(item => item.id === threadId);
    if (!find()) await threads.refresh(signal);
    activeThread.set(find() ?? { id: threadId });
    await messages.refresh(signal);
  }

  async function send(intent: string, text: string): Promise<boolean> {
    const thread = activeThread.get();
    if (!thread) throw new UserError('Open a thread first.');
    if (!text.trim()) throw new UserError('Write a message first.');
    const body = { thread_id: thread.id, intent, body: text };
    const { live } = await ws.command(`message:${thread.id}`, body, key => ws.api.sendMessage(body, key));
    if (!live || activeThread.get()?.id !== thread.id) return false;
    ws.say('Conversation message recorded. It was not sent to a harness.');
    await messages.refresh().catch(() => {});
    return true;
  }

  async function loadWorkbench(append = false, signal?: AbortSignal) {
    const project = requireProject(ws);
    const previous = append ? workbench.state.get().value : null;
    const at = previous?.offsets ?? { messages: 0, proposals: 0, turns: 0, cursor: 0 };
    const api = session.apiFor(signal);
    await workbench.load(async () => {
      const page = (offset: number) => ({ offset, limit: 100 });
      const [conversation, proposals, turns, labbook, consumer] = await Promise.all([api.astraConversation(project.id, page(at.messages)),
        api.astraProposals(project.id, page(at.proposals)), api.explainStatusTurns(project.id, page(at.turns)),
        api.labbook(project.id, at.cursor), api.coordinatorConsumerStatus(project.id)]);
      if (!Array.isArray(conversation.messages) || !Array.isArray(proposals.proposals) || !Array.isArray(turns.turns) || !Array.isArray(labbook.events)) {
        throw new UserError('The control plane did not return a complete coordinator projection.');
      }
      const entry = (kind: WorkbenchEntry['kind'], id: unknown, when: unknown, record: Ledger): WorkbenchEntry => ({ kind, id: `${kind}:${String(id)}`, at: String(when ?? ''), record });
      const next = [
        ...conversation.messages.filter(item => item.project_id === project.id && ['human', 'coordinator'].includes(item.sender_kind ?? '')).map(item => entry('message', item.id, item.created_at, item)),
        ...proposals.proposals.filter(item => safeProposal(item, project.id)).map(item => entry('proposal', item.id, item.created_at, item)),
        ...turns.turns.filter(item => item?.project_id === project.id).map(item => entry('turn', item.turn_id, item.answer?.created_at, item)),
        ...labbook.events.filter(item => !String(item.event_type).startsWith('astra_coordinator_')).map(item => entry('event', item.cursor, item.created_at, item)),
      ];
      return { entries: mergeEntries(previous?.entries ?? [], next), consumer, revision: conversation.conversation === null ? 0 : conversation.conversation?.revision ?? -1,
        offsets: { messages: at.messages + conversation.messages.length, proposals: at.proposals + proposals.proposals.length, turns: at.turns + turns.turns.length,
          cursor: labbook.events[labbook.events.length - 1]?.cursor ?? at.cursor },
        more: [conversation.messages, proposals.proposals, turns.turns].some(items => items.length === 100) || labbook.events.length === 200 };
    });
  }

  async function requestTurn(mode: CoordinatorMode, prompt: string): Promise<boolean> {
    const project = requireProject(ws);
    const current = workbench.state.get().value;
    if (!consumerAvailable(current?.consumer ?? null)) throw new UserError('The coordinator is not available. New coordinator requests are disabled.');
    const body = buildTurnBody(mode, prompt, current?.revision ?? null, context.get());
    const explain = mode === 'Explain status';
    try {
      const { live } = await ws.command(`coordinator:${project.id}:${mode}`, body, key => (explain
        ? ws.api.requestExplainStatusTurn(project.id, body, key) : ws.api.requestCoordinatorTurn(project.id, body, key)));
      if (!live) return false;
    } catch (error) {
      if (isKind(error, 'conflict')) throw new UserError('The selected coordinator context or conversation revision is stale. Refresh before requesting another turn.');
      throw error;
    }
    ws.say(explain ? 'Explain status turn requested. It is provider-disabled and runs only the mediated status read.'
      : 'Coordinator turn requested. It is provider-disabled and does not approve, grant, dispatch, or execute work.');
    await loadWorkbench().catch(() => {});
    return true;
  }

  const registerForm = (proposal: Ledger): FormSpec => ({ title: 'Register design', submit: 'Register design — execution not authorized', fields: [],
    confirm: 'I reviewed this complete candidate design.',
    details: [['Goal', String(proposal.design?.goal)], ['Success criterion', String(proposal.design?.success_criterion)], ['Protocol', String(proposal.design?.protocol)],
      ['Registration context digest', String(proposal.context_digest)]],
    effect: ['Review this complete candidate before registration. Registration does not authorize execution.'],
    async onSubmit() {
      if (!validCoordinatorDesign(proposal.design) || !isDigest(proposal.context_digest)) throw new UserError('This coordinator design proposal is incomplete or stale. Refresh before registering it.');
      const body = { expected_context_digest: proposal.context_digest };
      const { live } = await ws.command(`register-design:${proposal.id}`, body, key => ws.api.registerProposalDesign(proposal.id, body, key));
      if (live) { ws.say('Design registered. Execution is not authorized.'); await loadWorkbench().catch(() => {}); }
    } });

  const threadForm = (created: (threadId: string) => void): FormSpec => {
    const project = requireProject(ws);
    return { title: 'New thread', submit: 'Create thread', fields: [{ name: 'title', label: 'Title', kind: 'text', required: true, maxLength: 200 }],
      async onSubmit(values) {
        const body = { project_id: project.id, title: values.title };
        const { result, live } = await ws.command(`thread:${project.id}`, body, key => ws.api.createThread(body, key));
        if (!live) return;
        await threads.refresh().catch(() => {});
        created(result.id);
      } };
  };

  async function loadBinding(bindingId: string) {
    const project = requireProject(ws); const thread = activeThread.get();
    if (!thread) throw new UserError('Open a thread first.');
    binding.clear();
    await binding.load(() => ws.api.harnessSessionBinding(bindingId.trim()), value => {
      if (!validHarnessBinding(value, bindingId.trim(), project.id, thread.task_id)) {
        throw new UserError('The server binding is missing, stale, or does not belong to this thread/project. Context was not queued.');
      }
      return true;
    });
  }

  const harnessForm = (): FormSpec => {
    const thread = activeThread.get(); const bound = binding.state.get().value;
    if (!thread || !bound) throw new UserError('Fetch a current server-derived harness binding first.');
    const bindingId = String(bound.id);
    return { title: 'Send context to harness', submit: 'Queue context for harness',
      effect: ['This queues context only. It does not request an answer, start execution, or accept a result.'],
      details: [['Binding', bindingId], ['Admitted attempt', String(bound.admitted_attempt_id)], ['Attempt revision', String(bound.attempt_revision)]],
      fields: [{ name: 'context_revision', label: 'Context revision', kind: 'integer', required: true, min: 1 },
        { name: 'intent', label: 'Intent', kind: 'select', options: INTENTS },
        { name: 'body', label: 'Context message', kind: 'multiline', required: true, maxLength: 8000 }],
      async onSubmit(values) {
        if (activeThread.get()?.id !== thread.id || binding.state.get().value?.id !== bindingId) throw new UserError('Fetch a current server-derived harness binding first.');
        const body = { thread_id: thread.id, harness_session_binding_id: bindingId, context_revision: Number(values.context_revision), intent: values.intent, body: values.body };
        const { live } = await ws.command(`harness-context:${thread.id}:${bindingId}`, body, key => ws.api.enqueueHarnessDelivery(body, key));
        if (live) { ws.say('Context queued for harness delivery. It is not an answer, execution, or acceptance.'); await messages.refresh().catch(() => {}); }
      } };
  };

  async function cancelDelivery(delivery: Delivery) {
    if (!isRevision(delivery.revision) || !delivery.delivery_id) throw new UserError('This delivery has no usable revision.');
    const id = delivery.delivery_id; const body = { expected_revision: delivery.revision };
    const { live } = await ws.command(`context-cancel:${id}`, body, key => ws.api.cancelHarnessDelivery(id, body, key));
    if (live) { ws.say('Context cancellation recorded. This does not terminate a harness session.'); await messages.refresh().catch(() => {}); }
  }

  return { threads, messages, activeThread, workbench: workbench.state, binding: binding.state, context, openThread, send, loadWorkbench, requestTurn,
    registerForm, threadForm, loadBinding, harnessForm, cancelDelivery,
    toggleContext: (reference: ContextReference) => context.set(selected => toggleReference(selected, reference)) };
}
