import { createElement } from 'react';
import { describe, expect, it } from 'vitest';
import { PlanScreen } from '../../src/features/plans/PlanScreen';
import { FormSheet } from '../../src/ui/FormSheet';
import { initialValues } from '../../src/ui/form';
import { digest, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';
const task = { id: 't1', status: 'draft', revision: 2, plan_digest: digest(), project_id: 'proj1' }; const plan = { task_id: 't1', project_id: 'proj1', plan_digest: digest(), revision: 2, execution_spec: null, title: 'Plan' };
const setup = (routes: Record<string, Reply | Handler> = {}) => signedIn({ routes: { 'GET /projects/proj1/tasks': { json: { tasks: [task] } }, [`GET /tasks/t1/plans/${digest()}`]: { json: plan }, 'GET /interaction/projects/proj1/decisions': { json: { decisions: [] } }, ...routes } });
const RESOLVE = 'POST /interaction/decisions/resolve'; const decision = { id: 'd1', revision: 3, scope: { type: 'other' } }; const review = { id: 'd1', revision: 3, scope: { type: 'research_program' } };
describe('plans', () => {
  it('opens the immutable plan the task names and approves exactly it', async () => { const { app, net } = await setup({ 'POST /tasks/t1/approve': { json: {} } }); await app.plans.openPlan('t1'); await app.plans.approveForm(app.plans.plan.get().value!).onSubmit({}); expect(net.sent('POST /tasks/t1/approve')[0]!.body).toEqual({ expected_revision: 2, expected_plan_digest: digest() }); expect(app.workspace.notice.get()!.text).toContain('No execution was started'); });
  it.each([{ plan_digest: digest('b') }, { revision: 1 }, { task_id: 't2' }, { project_id: 'x' }, { execution_spec: undefined }])('refuses a plan with %j', async change => { const { app } = await setup({ [`GET /tasks/t1/plans/${digest()}`]: { json: { ...plan, ...change } } }); await expect(app.plans.openPlan('t1')).rejects.toThrow('matching immutable plan'); expect(app.plans.plan.get().value).toBeNull(); });
  it('approves a draft only', async () => { const { app, net } = await setup(); await expect(app.plans.approveForm({ task: { ...task, status: 'approved' }, plan }).onSubmit({})).rejects.toThrow('Only a draft'); expect(net.calls.every(call => call.method === 'GET')).toBe(true); });
});
describe('execution terms', () => {
  const spec = { argv: ['python', '-V'], input_snapshot_digest: digest('b'), pinned_skill_digests: [], output_paths: ['out.json'], profile: 'local-cpu', docker: null, network_enabled: false, max_output_bytes: 4096 };
  const egress = { profile: 'allowlist-proxy-v1', destinations: [{ host: 'data.example.com', port: 443 }], max_egress_bytes: 1000 };
  const publicFetch = { hosts: ['files.example.com'], files: [{ input: 'data', name: 'a.csv', url: 'https://files.example.com/a.csv', sha256: digest('e'), max_bytes: 70 }], max_bytes_total: 70, cache: true };
  const opened = async (extra: Record<string, unknown>) => {
    const made = await setup({ [`GET /tasks/t1/plans/${digest()}`]: { json: { ...plan, purpose: 'Why', budget_cents: 5, max_duration_seconds: 60, execution_spec: { ...spec, ...extra } } }, 'POST /tasks/t1/approve': { json: {} }, 'PUT /tasks/t1/plan': { json: {} } });
    await made.app.plans.openPlan('t1'); return { ...made, view: made.app.plans.plan.get().value! };
  };
  const posts = (net: Awaited<ReturnType<typeof opened>>['net']) => net.calls.filter(call => call.method !== 'GET');
  it.each([[{ gpu_access: true }, 'gpu_access'], [{ egress: { ...egress, bypass: true } }, 'egress.bypass'], [{ network_enabled: true }, 'network_enabled'], [{ argv: 'python' }, 'argv']])('refuses to approve %j and sends nothing', async (extra, term) => {
    const { app, net, view } = await opened(extra); await expect(app.plans.approveForm(view).onSubmit({})).rejects.toThrow(`cannot show (${term})`); expect(() => app.plans.reviseForm(view)).toThrow(`cannot show (${term})`); expect(posts(net)).toEqual([]);
  });
  it('lists the network and limits in the approval sheet', async () => {
    const { app, net, view } = await opened({ egress, max_scratch_bytes: 2097152 }); const sheet = await render(createElement(FormSheet, { spec: app.plans.approveForm(view), onClose: () => {} }), app); const shown = sheet.text();
    for (const line of ['OUTBOUND ALLOWED via allow-list proxy to data.example.com:443 (at most 1000 bytes)', 'At most 4096 bytes', '2097152 bytes']) { expect(shown).toContain(line); expect(shown.indexOf(line)).toBeLessThan(shown.indexOf('I reviewed the plan')); }
    await sheet.flip('I reviewed the plan with exactly this digest.', true); await sheet.press('Approve this plan'); expect(net.sent('POST /tasks/t1/approve')).toHaveLength(1);
  });
  it('escapes plan text on the card and the approval sheet', async () => {
    const { app, view } = await opened({ argv: ['x\nNetwork: none'], egress }); const unsafe = { ...view, plan: { ...view.plan, title: 'T\u202e', purpose: 'P\nQ' } };
    const sheet = await render(createElement(FormSheet, { spec: app.plans.approveForm(unsafe), onClose: () => {} }), app); expect(sheet.text()).toContain('x\\nNetwork: none'); expect(sheet.text()).toContain('T\\u202E');
    const { app: other } = await setup({ [`GET /tasks/t1/plans/${digest()}`]: { json: unsafe.plan } }); const screen = await render(createElement(PlanScreen, { taskId: 't1' }), other);
    for (const line of ['x\\nNetwork: none', 'T\\u202E', 'P\\nQ']) expect(screen.text()).toContain(line);
  });
  it('blocks approval when a required field is absent', async () => { const { app, net, view } = await opened({ profile: undefined }); await expect(app.plans.approveForm(view).onSubmit({})).rejects.toThrow('cannot show (profile)'); expect(posts(net)).toEqual([]); });
  it('disables review with the visible reason when a term is unknown', async () => {
    const { app } = await opened({ gpu_access: true }); const screen = await render(createElement(PlanScreen, { taskId: 't1' }), app); expect(screen.button('Review approval').props.disabled).toBe(true); expect(screen.button('Revise proposal').props.disabled).toBe(false);
    expect(screen.text()).toContain('This plan has an execution term this screen cannot show (gpu_access).'); expect(screen.text()).toContain('python -V');
    await screen.settle(() => app.session.refreshRecovery()); expect(screen.button('Review approval').props.disabled).toBe(true);
  });
  it.each([[{}, 'argv'], ['python -V', 'execution_spec'], [7, 'execution_spec']])('shows a blocked card for the malformed specification %j, as the desktop does', async (execution_spec, term) => {
    const { app, net } = await setup({ [`GET /tasks/t1/plans/${digest()}`]: { json: { ...plan, execution_spec } } }); const screen = await render(createElement(PlanScreen, { taskId: 't1' }), app);
    expect(screen.text()).toContain('This plan has an execution term this screen cannot show'); expect(screen.text()).toContain(term); expect(screen.button('Review approval').props.disabled).toBe(true);
    const view = app.plans.plan.get().value!; await expect(app.plans.approveForm(view).onSubmit({})).rejects.toThrow('cannot show'); expect(() => app.plans.reviseForm(view)).toThrow('updated client or via the control-plane API (PUT /tasks/{id}/plan)'); expect(posts(net)).toEqual([]);
  });
  it('shows outbound access and permits review of an egress plan', async () => { const { app } = await opened({ egress }); const screen = await render(createElement(PlanScreen, { taskId: 't1' }), app); expect(screen.text()).toContain('OUTBOUND ALLOWED'); expect(screen.button('Review approval').props.disabled).toBe(false); });
  it.each([['public_fetch', { public_fetch: publicFetch }], ['egress', { egress, max_scratch_bytes: 2097152 }]])('keeps %s when only the title is revised', async (name, extra) => {
    const { app, net, view } = await opened(extra); const form = app.plans.reviseForm(view); expect(form.effect!.join(' ')).toContain(`carried over unchanged: ${name}`); await form.onSubmit({ ...initialValues(form), title: 'New' });
    expect(posts(net)).toHaveLength(1); expect(posts(net)[0]!.body).toMatchObject({ title: 'New' }); expect((posts(net)[0]!.body as { execution_spec: unknown }).execution_spec).toEqual({ ...spec, ...extra });
  });
  it('refuses a profile change that the carried terms do not allow', async () => { const { app, net, view } = await opened({ egress }); const form = app.plans.reviseForm(view); await expect(form.onSubmit({ ...initialValues(form), profile: 'kubernetes-opencode' })).rejects.toThrow('via the control-plane API (PUT /tasks/{id}/plan)'); expect(posts(net)).toEqual([]); });
});
describe('decisions', () => {
  it('requires a rationale for a research-program review', async () => { const { app, net } = await setup({ [RESOLVE]: { json: {} } }); await expect(app.plans.resolve(review, 'approve', ' ')).rejects.toThrow('requires a human rationale'); await app.plans.resolve(review, 'approve', ' sound '); await app.plans.resolve(decision, 'reject', ''); expect(net.sent(RESOLVE).map(call => call.body)).toEqual([{ decision_id: 'd1', expected_revision: 3, decision: 'approve', rationale: 'sound' }, { decision_id: 'd1', expected_revision: 3, decision: 'reject' }]); });
  it('retries an unknown outcome with the original rationale and key', async () => {
    const { app, net } = await setup({ [RESOLVE]: { status: 500 } }); await expect(app.plans.resolve(review, 'approve', 'first')).rejects.toThrow('outcome is unknown'); await expect(app.plans.resolve(review, 'reject', 'other')).rejects.toThrow('earlier choice'); net.routes[RESOLVE] = { json: {} }; await app.plans.resolve(review, 'approve', 'second');
    const [first, second, ...rest] = net.sent(RESOLVE); expect(rest).toEqual([]); expect(second!.body).toEqual(first!.body); expect(second!.headers['Idempotency-Key']).toBe(first!.headers['Idempotency-Key']); expect(app.plans.unresolved.get()).toEqual({});
  });
  it('forgets a refused resolution', async () => { const { app, net } = await setup({ [RESOLVE]: { status: 409 } }); await expect(app.plans.resolve(review, 'approve', 'first')).rejects.toThrow('revision is stale'); net.routes[RESOLVE] = { status: 403 }; await expect(app.plans.resolve(review, 'reject', 'second')).rejects.toThrow('not authorized'); expect(net.sent(RESOLVE)[1]!.body).toMatchObject({ decision: 'reject', rationale: 'second' }); expect(app.session.canMutate()).toBe(true); });
});
