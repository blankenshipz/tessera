import { expect, it } from 'vitest';
import { signedIn, tick, type Reply } from '../fakes';

const rows = (from: number, count: number) => Array.from({ length: count }, (_item, index) => ({ id: `t${from + index}` }));
it('pages explicitly and refreshes every page on screen', async () => {
  const { app, net } = await signedIn({ routes: { 'GET /projects/proj1/tasks': call => ({ json: { tasks: call.path.includes('offset=0&') ? rows(0, 100) : rows(100, 5) } }) } }); const { tasks } = app.plans;
  await tasks.refresh(); expect(tasks.state.get()).toMatchObject({ more: true }); expect(net.sent('GET /projects/proj1/tasks')).toHaveLength(1);
  await tasks.more(); expect(tasks.state.get().items).toHaveLength(105); expect(tasks.state.get().more).toBe(false);
  await tasks.refresh(); expect(tasks.state.get().items).toHaveLength(105);
});
it('keeps the last good rows under an error', async () => {
  const { app, net } = await signedIn({ routes: { 'GET /projects/proj1/tasks': { json: { tasks: rows(0, 2) } } } }); await app.plans.tasks.refresh();
  for (const reply of [{ status: 503 }, { json: {} }, { json: { tasks: [{}] } }] as Reply[]) { net.routes['GET /projects/proj1/tasks'] = reply; await expect(app.plans.tasks.refresh()).rejects.toThrow(); expect(app.plans.tasks.state.get()).toMatchObject({ items: rows(0, 2), loading: false, error: expect.any(String) }); }
});
it('drops a reply that arrives after the list was cleared', async () => {
  const waiting: ((reply: Reply) => void)[] = []; const { app } = await signedIn({ routes: { 'GET /projects/proj1/tasks': () => new Promise<Reply>(resolve => { waiting.push(resolve); }) } });
  const pending = app.plans.tasks.refresh(); await tick(); app.plans.tasks.clear(); waiting[0]!({ json: { tasks: rows(0, 1) } }); await pending;
  expect(app.plans.tasks.state.get()).toMatchObject({ items: [], loading: false });
});
it('drops the reply of an earlier project', async () => {
  const waiting: ((reply: Reply) => void)[] = []; const { app } = await signedIn({ routes: { 'GET /projects/proj1/tasks': () => new Promise<Reply>(resolve => { waiting.push(resolve); }) } });
  const pending = app.plans.tasks.refresh(); await tick(); app.workspace.select({ id: 'proj2' }); waiting[0]!({ json: { tasks: rows(0, 1) } }); await pending; expect(app.plans.tasks.state.get().items).toEqual([]);
});
