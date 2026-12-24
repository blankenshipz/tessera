import type { Grant, RecoveryRecord, RemoteWorkflow, Worker } from '../../api/types';
import { UserError } from '../../core/errors';
import { isRevision } from '../../core/format';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';

export function workflowText(workflow: RemoteWorkflow): string {
  if (workflow.state === 'prepared') return 'Execution admission/package intent is recorded; no run observation is recorded.';
  if (workflow.state === 'running') return 'A remote run observation is recorded; it is not a result, evidence, or conclusion.';
  if (workflow.state === 'unknown') return 'Remote state is unknown; execution, cost exposure, and termination require reconciliation.';
  if (workflow.reconciliation?.termination_confirmed) {
    return workflow.operation_desired_state === 'cancel_requested'
      ? 'Requested stop has confirmed cancellation from attributed operational evidence only; evidence and conclusions remain separate.'
      : 'Termination is confirmed by attributed operational evidence only; evidence and conclusions remain separate.';
  }
  return 'An exit is observed but termination is not confirmed; reconciliation remains required.';
}
export const canRequestStop = (workflow: RemoteWorkflow) => !workflow.reconciliation?.termination_confirmed && workflow.operation_desired_state !== 'cancel_requested';
export const canCancelRecovery = (record: RecoveryRecord) => ['identity_lost', 'cancel_requested'].includes(record.state ?? '');
const RECOVERY_STATES = ['identity_lost', 'cancel_requested', 'terminal_confirmed', 'unresolved'];

export function createOperationsController(ws: Workspace) {
  const { session } = ws;
  const workers = createPagedList<Worker>(ws, 'worker', { pageSize: 100, check: item => typeof item?.id === 'string' && item.project_id === ws.project.get()?.id,
    fetch: async (page, signal) => (await session.apiFor(signal).workers(requireProject(ws).id, page)).workers });
  const validWorkflow = (item: RemoteWorkflow) => /^[0-9a-f]{32}$/.test(item?.operation_id ?? '') && item.project_id === ws.project.get()?.id &&
    ['prepared', 'running', 'unknown', 'exited'].includes(item.state ?? '') && item.operational_only === true;
  const workflows = createPagedList<RemoteWorkflow>(ws, 'remote workflow', { pageSize: 100, check: validWorkflow,
    fetch: async (page, signal) => (await session.apiFor(signal).remoteWorkflows(requireProject(ws).id, page)).remote_workflows });
  const workflow = createRecord<RemoteWorkflow>(ws, 'remote workflow');
  const grant = createRecord<Grant>(ws, 'execution grant');
  const recovery = createRecord<{ operationId: string; record: RecoveryRecord | null }>(ws, 'recovery record');

  async function openWorkflow(id: string, signal?: AbortSignal) {
    if (workflow.state.get().value?.operation_id !== id) { workflow.clear(); recovery.clear(); }
    await workflow.load(() => session.apiFor(signal).remoteWorkflow(id), value => value.operation_id === id && validWorkflow(value));
  }
  async function currentGrant(item: RemoteWorkflow): Promise<Grant & { revision: number }> {
    const project = requireProject(ws);
    const value = await ws.api.executionGrant(item.grant_id ?? '');
    if (value?.id !== item.grant_id || value.project_id !== project.id || !isRevision(value.revision)) {
      throw new UserError('The current grant does not match this project record. Refresh the workflow projection.');
    }
    return value as Grant & { revision: number };
  }

  const stopForm = (item: RemoteWorkflow): FormSpec => ({ title: 'Request stop', submit: 'Request stop', fields: [], confirm: 'Request a stop for this exact operation.',
    details: [['Operation', item.operation_id], ['Grant', String(item.grant_id)]],
    effect: ['This fences new work but does not confirm termination, settle exposure, link evidence, or resolve a conclusion.'],
    async onSubmit() {
      const fresh = await currentGrant(item);
      if (fresh.status === 'cancel_requested') { ws.say('Stop was already requested. Termination remains unconfirmed until reconciled operational evidence says otherwise.'); return; }
      if (fresh.status !== 'active') throw new UserError('The current execution grant cannot be used for a stop request. Refresh the workflow projection.');
      const body = { expected_revision: fresh.revision };
      const { live } = await ws.command(`remote-stop:${item.operation_id}:${fresh.id}`, body, key => ws.api.revokeExecutionGrant(fresh.id ?? '', body, key));
      if (!live) return;
      ws.say('Stop requested. This fences new work but does not confirm termination, settle exposure, link evidence, or resolve a conclusion.');
      await openWorkflow(item.operation_id).catch(() => {});
    } });

  async function loadRecovery(item: RemoteWorkflow) {
    await recovery.load(async () => {
      const records = (await ws.api.recoveryReconciliations(item.grant_id ?? '')).recovery_reconciliations;
      if (!Array.isArray(records)) throw new UserError('The control plane did not return recovery records.');
      const record = records.find(entry => entry.operation_id === item.operation_id) ?? null;
      if (record && (!isRevision(record.revision) || !RECOVERY_STATES.includes(record.state ?? ''))) throw new UserError('The control plane returned an unrecognized recovery record.');
      return { operationId: item.operation_id, record };
    });
  }

  const recoveryForm = (item: RemoteWorkflow, record: RecoveryRecord): FormSpec => ({ title: 'Request lost-worker recovery cancellation', submit: 'Request cancellation', fields: [],
    confirm: 'Request cancellation against exactly these revisions.',
    details: [['Operation', item.operation_id], ['Recovery revision', String(record.revision)], ['Grant revision', String(record.grant_revision ?? 'not recorded')], ['State', String(record.state)]],
    effect: ['It does not confirm termination, retry the operation, create a new lease, or settle exposure.'],
    async onSubmit() {
      if (!canCancelRecovery(record)) throw new UserError('This recovery record no longer accepts a cancellation request.');
      const fresh = await currentGrant(item);
      const body = { expected_grant_revision: fresh.revision, expected_recovery_revision: record.revision, operation_id: item.operation_id, request_cancellation: true };
      const { live } = await ws.command(`recovery-cancel:${item.operation_id}`, body, key => ws.api.reconcileLostWorkerOperation(fresh.id ?? '', body, key));
      if (!live) return;
      ws.say('Recovery cancellation requested. Termination and exposure remain unresolved until independently reconciled evidence is recorded.');
      await Promise.allSettled([openWorkflow(item.operation_id), loadRecovery(item)]);
    } });

  return { workers, workflows, workflow: workflow.state, grant: grant.state, recovery: recovery.state, openWorkflow, stopForm, loadRecovery, recoveryForm,
    async openGrant(id: string, signal?: AbortSignal) {
      const project = requireProject(ws);
      if (grant.state.get().value?.id !== id) grant.clear();
      await grant.load(() => session.apiFor(signal).executionGrant(id), value => value.id === id && value.project_id === project.id);
    } };
}
