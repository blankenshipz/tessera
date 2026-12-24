import type { Decision, Open, Plan, RemoteExecution, Task } from '../../api/types';
import { isKind, UserError } from '../../core/errors';
import { isDigest, isRevision } from '../../core/format';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import { buildDecisionBody, buildReviseBody, buildTaskBody, carriedTermsNote, planTermLines, reviseFields, reviseRefusal, TASK_FIELDS, validTaskPlan, visibleText, type RemoteChoice } from './model';

export interface PlanView { task: Task; plan: Plan }
interface Resolution { projectId: string; revision: number | undefined; body: Record<string, unknown> }

export function createPlansController(ws: Workspace) {
  const { session } = ws;
  const tasks = createPagedList<Task>(ws, 'plan', { pageSize: 100, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).tasks(requireProject(ws).id, page)).tasks });
  const decisions = createPagedList<Decision>(ws, 'decision', { pageSize: 100, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).decisions(requireProject(ws).id, page)).decisions });
  const plan = createRecord<PlanView>(ws, 'immutable plan');
  const revisions = createRecord<Open>(ws, 'plan revision history');
  const autonomy = createRecord<{ sessions: Open[] }>(ws, 'autonomy projection');
  const remote = createRecord<{ routes: RemoteExecution[] }>(ws, 'remote execution projection');
  /** Resolutions whose outcome is not known yet. A retry repeats the original rationale. */
  const unresolved = createStore<Record<string, Resolution>>({});
  ws.onClear(() => unresolved.set({}));

  async function openPlan(taskId: string, signal?: AbortSignal) {
    const project = requireProject(ws);
    if (plan.state.get().value?.task.id !== taskId) { plan.clear(); revisions.clear(); autonomy.clear(); remote.clear(); }
    await tasks.refresh(signal);
    const task = tasks.state.get().items.find(item => item.id === taskId);
    if (!task) throw new UserError('This plan is not in the loaded list. Return to Plans and refresh.');
    await plan.load(async () => ({ task, plan: await session.apiFor(signal).taskPlan(taskId, task.plan_digest ?? '') }),
      view => validTaskPlan(view.plan, task, project.id));
  }

  async function approve(view: PlanView) {
    if (view.task.status !== 'draft') throw new UserError('Only a draft plan can be approved.');
    const { blocked } = planTermLines(view.plan);
    if (blocked !== null) throw new UserError(blocked);
    const body = { expected_revision: view.task.revision, expected_plan_digest: view.plan.plan_digest };
    const { live } = await ws.command(`approve:${view.task.id}`, body, key => ws.api.approve(view.task.id, body, key));
    if (!live) return;
    ws.say('Plan approval recorded. No execution was started.');
    await openPlan(view.task.id).catch(() => {});
  }

  /** The digest covers every execution term, so the sheet lists them all above the confirmation. */
  const approveForm = (view: PlanView): FormSpec => {
    const { lines, blocked } = planTermLines(view.plan);
    return { title: 'Approve this plan', submit: 'Approve this plan', fields: [],
      confirm: 'I reviewed the plan with exactly this digest.',
      effect: [...(blocked === null ? [] : [blocked]), 'Approving a plan does not run an experiment, issue a grant or spend funds.'],
      details: [['Plan', visibleText(view.plan.title ?? view.task.id)], ['Plan digest', view.plan.plan_digest ?? ''], ['Task revision', String(view.task.revision)], ...lines],
      onSubmit: () => approve(view) };
  };

  const createForm = (): FormSpec => {
    const project = requireProject(ws);
    return { title: 'Draft a research plan', submit: 'Save draft', fields: TASK_FIELDS,
      effect: ['Creating or approving a plan does not run an experiment or spend funds.'],
      async onSubmit(values) {
        const body = buildTaskBody(values);
        const { live } = await ws.command(`task:${project.id}`, body, key => ws.api.createTask(project.id, body, key));
        if (!live) return;
        ws.say('Plan draft recorded. No execution was started.');
        await tasks.refresh().catch(() => {});
      } };
  };

  const reviseForm = (view: PlanView): FormSpec => {
    const refused = reviseRefusal(view.plan);
    if (refused !== null) throw new UserError(refused);
    const carried = carriedTermsNote(view.plan);
    return { title: 'Revise proposal', submit: 'Save revised proposal', fields: reviseFields(view.plan),
      details: [['Current proposal revision', String(view.plan.revision)], ['Immutable digest', view.plan.plan_digest ?? '']],
      effect: ['A revision replaces the approval basis. It does not approve, admit, dispatch, or run work.', ...(carried === null ? [] : [carried])],
      async onSubmit(values) {
        if (!isRevision(view.task.revision)) throw new UserError(STALE_REVIEW);
        const body = buildReviseBody(view.task.revision, values, view.plan);
        const { live } = await ws.command(`revise-task:${view.task.id}`, body, key => ws.api.reviseTaskPlan(view.task.id, body, key));
        if (!live) return;
        ws.say('Proposal revision recorded. The prior approval basis is invalidated; no admission, dispatch, or run occurred.');
        await openPlan(view.task.id).catch(() => {});
      } };
  };

  async function resolve(decision: Decision, choice: 'approve' | 'reject', rationale: string) {
    const project = requireProject(ws);
    const waiting = unresolved.get()[decision.id];
    const retry = waiting?.projectId === project.id && waiting.revision === decision.revision ? waiting : null;
    if (retry && retry.body.decision !== choice) throw new UserError('An earlier choice for this decision has an unknown outcome. Refresh before choosing differently.');
    const record = retry ?? { projectId: project.id, revision: decision.revision, body: buildDecisionBody(decision, choice, rationale) };
    const forget = () => unresolved.set(({ [decision.id]: _done, ...rest }) => rest);
    unresolved.set(all => ({ ...all, [decision.id]: record }));
    try {
      const { live } = await ws.command(`decision:${decision.id}`, record.body, key => ws.api.resolveDecision(record.body, key));
      if (!live) return;
      forget();
      ws.say(`Decision ${choice === 'approve' ? 'approval' : 'rejection'} recorded. This is an intent record; no grant or execution started.`);
      await decisions.refresh().catch(() => {});
    } catch (error) {
      // Only an unknown outcome has to be retried with exactly the same request.
      if (isKind(error, 'unknown_outcome', 'unavailable')) throw new UserError('Decision outcome is unknown. Refresh this project before retrying; retry will keep the original request and command identifier.');
      if (!isKind(error, 'stale')) forget();
      if (isKind(error, 'conflict')) throw new UserError('Decision was not recorded because its revision is stale, it expired, or it is no longer pending. Refresh before taking another action.');
      if (isKind(error, 'unauthorized', 'forbidden')) throw new UserError('This session is not authorized to resolve the decision.');
      throw error;
    }
  }

  async function loadRemote(taskId: string) {
    const project = requireProject(ws); const org = ws.identity()?.organizationId;
    await remote.load(async () => ({ routes: (await ws.api.remoteExecutions(taskId)).routes as RemoteExecution[] }), ({ routes }) =>
      Array.isArray(routes) && routes.length <= 32 && routes.every(route => route.task_id === taskId && route.project_id === project.id && route.org_id === org &&
        route.provider_enabled === false && route.live_activation === 'blocked' && isRevision(route.revision) && isDigest(route.proposal_digest)));
  }

  const remoteForm = (taskId: string, route: RemoteExecution, choice: RemoteChoice, label: string): FormSpec => ({
    title: label, submit: label, fields: [], confirm: 'I reviewed this exact remote proposal digest.',
    details: [['Route', route.id], ['Revision', String(route.revision)], ['Proposal digest', route.proposal_digest ?? '']],
    effect: ['Pause requests stop/hold, not process suspension. Unknown effects require reconciliation, not automatic retry.'],
    async onSubmit() {
      const body = { expected_revision: route.revision, proposal_digest: route.proposal_digest, command: choice };
      const { live } = await ws.command(`remote:${route.id}:${choice}`, body, key => ws.api.remoteExecutionCommand(route.id, body, key));
      if (live) { ws.say('Remote command recorded. It does not confirm a remote effect.'); await loadRemote(taskId).catch(() => {}); }
    } });

  return { tasks, decisions, plan: plan.state, revisions: revisions.state, autonomy: autonomy.state, remote: remote.state, unresolved,
    openPlan, approveForm, createForm, reviseForm, resolve, loadRemote, remoteForm,
    loadRevisions: async (taskId: string) => { await revisions.load(() => ws.api.revisions(taskId)); },
    async loadAutonomy(taskId: string) {
      const project = requireProject(ws); const org = ws.identity()?.organizationId;
      await autonomy.load(async () => ({ sessions: (await ws.api.autonomySessions(taskId)).sessions as Open[] }), ({ sessions }) =>
        Array.isArray(sessions) && sessions.length <= 32 && sessions.every(item => item.task_id === taskId && item.project_id === project.id &&
          item.org_id === org && item.execution_enabled === false && item.provider_enabled === false && item.live_activation === 'blocked'));
    } };
}
