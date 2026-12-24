import { describe, expect, it } from 'vitest';
import type { RecoveryRecord, RemoteWorkflow } from '../../src/api/types';
import { signedIn, type Handler, type Reply } from '../fakes';

const OP = '0a'.repeat(16);
const item: RemoteWorkflow = { operation_id: OP, project_id: 'proj1', grant_id: 'g1', state: 'running', operational_only: true } as RemoteWorkflow;
const grant = { id: 'g1', project_id: 'proj1', status: 'active', revision: 5 };
const lost: RecoveryRecord = { operation_id: OP, state: 'identity_lost', revision: 3, grant_revision: 5 } as RecoveryRecord;
const REVOKE = 'POST /execution-grants/g1/revoke'; const RECOVERY = '/execution-grants/g1/recovery-reconciliations';
const setup = (routes: Record<string, Reply | Handler> = {}) => signedIn({ routes: { 'GET /execution-grants/g1': { json: grant }, [`GET /remote-workflows/${OP}`]: { json: item },
  [`GET ${RECOVERY}`]: { json: { recovery_reconciliations: [lost] } }, [REVOKE]: { json: {} }, [`POST ${RECOVERY}`]: { json: {} }, ...routes } });
const commands = (net: Awaited<ReturnType<typeof setup>>['net']) => net.calls.filter(call => call.method !== 'GET');

describe('requesting a stop', () => {
  it('revokes the grant at the revision just read, and claims no termination', async () => {
    const { app, net } = await setup(); await app.operations.stopForm(item).onSubmit({});
    expect(commands(net).map(call => [call.path, call.body])).toEqual([['/execution-grants/g1/revoke', { expected_revision: 5 }]]);
    expect(app.workspace.notice.get()!.text).toContain('does not confirm termination'); expect(app.operations.workflow.get().value).toEqual(item);
  });
  it('repeats the same command after an unknown outcome', async () => {
    const { app, net } = await setup({ [REVOKE]: { bytes: new TextEncoder().encode('not json') } }); const form = app.operations.stopForm(item);
    await expect(form.onSubmit({})).rejects.toMatchObject({ kind: 'unknown_outcome' }); expect(app.session.canMutate()).toBe(true);
    net.routes[REVOKE] = { json: {} }; await form.onSubmit({});
    const [first, second] = commands(net); expect(second!.body).toEqual(first!.body); expect(second!.headers['Idempotency-Key']).toBe(first!.headers['Idempotency-Key']);
  });
  it('sends nothing when a stop was already requested', async () => {
    const { app, net } = await setup({ 'GET /execution-grants/g1': { json: { ...grant, status: 'cancel_requested' } } }); await app.operations.stopForm(item).onSubmit({});
    expect(commands(net)).toEqual([]); expect(app.workspace.notice.get()!.text).toContain('already requested');
  });
  it.each([[{ status: 'expired' }, 'cannot be used'], [{ id: 'g2' }, 'does not match'], [{ project_id: 'other' }, 'does not match'], [{ revision: null }, 'does not match']])('sends nothing for a grant with %j', async (change, message) => {
    const { app, net } = await setup({ 'GET /execution-grants/g1': { json: { ...grant, ...change } } });
    await expect(app.operations.stopForm(item).onSubmit({})).rejects.toThrow(message); expect(commands(net)).toEqual([]);
  });
});

describe('lost-worker recovery', () => {
  it('requests cancellation against both revisions', async () => {
    const { app, net } = await setup(); await app.operations.loadRecovery(item); expect(app.operations.recovery.get().value).toEqual({ operationId: OP, record: lost });
    await app.operations.recoveryForm(item, lost).onSubmit({});
    expect(commands(net).map(call => [call.path, call.body])).toEqual([[RECOVERY, { expected_grant_revision: 5, expected_recovery_revision: 3, operation_id: OP, request_cancellation: true }]]);
    expect(app.workspace.notice.get()!.text).toContain('remain unresolved');
  });
  it.each(['terminal_confirmed', 'unresolved'])('sends nothing for a %s record', async state => {
    const { app, net } = await setup(); await expect(app.operations.recoveryForm(item, { ...lost, state } as RecoveryRecord).onSubmit({})).rejects.toThrow('no longer accepts'); expect(commands(net)).toEqual([]);
  });
  it('refuses records it does not recognize, and shows none as none', async () => {
    const { app, net } = await setup(); const answer = (json: unknown) => { net.routes[`GET ${RECOVERY}`] = { json }; return app.operations.loadRecovery(item); };
    await expect(answer({})).rejects.toThrow('did not return recovery records');
    for (const change of [{ state: 'settled' }, { revision: 'x' }]) await expect(answer({ recovery_reconciliations: [{ ...lost, ...change }] })).rejects.toThrow('unrecognized recovery record');
    await answer({ recovery_reconciliations: [{ ...lost, operation_id: '0b'.repeat(16) }] }); expect(app.operations.recovery.get().value).toEqual({ operationId: OP, record: null });
  });
});
