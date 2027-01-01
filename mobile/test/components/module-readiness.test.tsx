import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { READINESS_TEXT as TEXT, READINESS_TITLE } from '../../src/features/projects/readiness';
import { signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const USED = 'GET /projects/proj1/modules'; const SERVER = 'GET /modules'; const CAMPAIGNS = 'GET /projects/proj1/campaigns';
const robotics = { module_id: 'tessera.robotics', installed: true, enabled: true, activated_at: '2030-01-01T00:00:00Z' };
const active = { ...robotics, active: true, required_checks: ['simulation-review'] };
async function hub(routes: Record<string, Reply | Handler> = {}) {
  const made = await signedIn({ routes: { 'GET /interaction/projects/proj1/decisions': { json: { decisions: [] } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } }, [USED]: { json: { modules: [robotics] } }, [SERVER]: { json: { modules: [active] } }, [CAMPAIGNS]: { json: { campaigns: [{ id: 'c1', status: 'running', created_at: '2030-01-01T00:00:00Z' }, { id: 'c2', status: 'failed' }] } }, ...routes } });
  const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route: { name: 'hub' } })); await view.settle();
  return { ...made, view, lines: () => view.text().split('\n') };
}
/** The hub's own campaign count sends the same request once, before the card does. */
const campaignReads = (net: Awaited<ReturnType<typeof hub>>['net']) => net.calls.filter(call => call.path.endsWith('/projects/proj1/campaigns?offset=0&limit=50')).length;

describe('module readiness card on the hub', () => {
  it('shows readiness, required checks and project-wide counts, and only reads', async () => {
    const { net, view, lines } = await hub();
    for (const line of [READINESS_TITLE, 'Robotics', 'Ready', 'Required checks: simulation-review.', 'Campaigns in this project: 2', 'By status: 1 running · 1 failed', TEXT.scope]) expect(lines()).toContain(line);
    expect(campaignReads(net)).toBe(2); expect(view.has(READINESS_TITLE)).toBe(false); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
  it('guides a project without campaigns', async () => { const { lines } = await hub({ [CAMPAIGNS]: { json: { campaigns: [] } } }); expect(lines()).toContain(TEXT.empty); expect(lines()).toContain(TEXT.guidance); });
  it('is absent for a project without a covered module', async () => {
    const { net, lines } = await hub({ [USED]: { json: { modules: [{ ...robotics, module_id: 'tessera.trading' }] } }, [SERVER]: { json: { modules: [{ ...active, module_id: 'tessera.trading' }] } } });
    expect(lines()).not.toContain(READINESS_TITLE); expect(lines()).toContain('Trading'); expect(campaignReads(net)).toBe(1);
  });
  it('withdraws Ready and marks the counts as old after a 408, without failing the hub', async () => {
    const { app, net, view, lines } = await hub(); net.routes[SERVER] = { status: 408 };
    let asked = 0; net.routes[CAMPAIGNS] = () => (asked++ ? { status: 408 } : { json: { campaigns: [] } });
    await view.settle(() => app.polling.refresh('hub')); expect(lines()).not.toContain('Ready'); expect(lines()).toContain('By status: 1 running · 1 failed'); expect(view.text()).toContain(TEXT.activityOld); expect(view.has('Try again')).toBe(false);
  });
  it('does not claim Ready when the server refuses its list', async () => {
    const { lines, view } = await hub({ [SERVER]: { status: 409, json: { code: 'module_disabled_on_server' } } });
    expect(lines()).not.toContain('Ready'); expect(lines()).toContain('Enabled; activation not confirmed on this server'); expect(view.text()).toContain(TEXT.serverMissing);
  });
  it('drops an answer that arrives after the hub closed, and asks again on return', async () => {
    let resolve!: (reply: Reply) => void; const { app, net, view, lines } = await hub(); expect(lines()).toContain('Ready');
    net.routes[SERVER] = () => new Promise<Reply>(done => { resolve = done; }); await view.settle(() => { void app.polling.refresh('hub').catch(() => {}); });
    await view.settle(() => app.dispatch({ type: 'push', route: { name: 'experiments' } })); await view.settle(() => resolve({ json: { modules: [active] } }));
    await view.settle(() => app.dispatch({ type: 'pop' })); expect(lines()).toContain(READINESS_TITLE); expect(lines()).not.toContain('Ready');
    await view.settle(() => resolve({ json: { modules: [active] } })); await view.settle(); expect(lines()).not.toContain(TEXT.reading);
  });
  it('stays Ready when the app goes to the background during a read', async () => {
    const { app, net, phase, view, lines } = await hub(); expect(lines()).toContain('Ready'); const before = view.text();
    net.routes[SERVER] = () => new Promise<Reply>(() => {}); await view.settle(() => { void app.polling.refresh('hub').catch(() => {}); });
    await view.settle(() => phase('background')); await view.settle(() => phase('active')); await view.settle();
    expect(view.text()).toBe(before);
  });
  it('does not bring back a card whose project was refused under Domain modules', async () => {
    const { app, net, view, lines } = await hub(); net.routes[USED] = { status: 403 };
    await view.settle(() => app.dispatch({ type: 'push', route: { name: 'projectModules' } })); await view.settle(); expect(app.projects.readiness.card.get()).toBeNull();
    net.routes[USED] = { status: 408 }; await view.settle(() => app.dispatch({ type: 'pop' })); await view.settle();
    expect(lines()).not.toContain(READINESS_TITLE); expect(lines()).not.toContain('By status: 1 running · 1 failed');
  });
  const ATTRIBUTED: Record<string, Reply> = Object.fromEntries(['c1', 'c2'].map((id, index) => [`GET /campaigns/${id}`, { json: { id, project_id: 'proj1', revision: 1, status: 'running', spec_digest: String(index).repeat(64), spec: { name: `Spec of ${id}`, module_id: id === 'c1' ? 'tessera.robotics' : null } } }]));
  const LISTED = { [CAMPAIGNS]: { json: { campaigns: ['c1', 'c2'].map((id, index) => ({ id, status: 'running', spec_digest: String(index).repeat(64), created_at: '2029-12-30T00:00:00Z', updated_at: '2029-12-31T00:00:00Z' })) } } };
  const LATEST = 'Open latest Robotics campaign'; const ALL = 'Open project campaigns, from Robotics';
  it('shows the campaigns of the module and opens the latest one or the list, each with a way back', async () => {
    const { app, view, lines } = await hub({ ...LISTED, ...ATTRIBUTED });
    for (const line of ['Campaigns that use this module: 1', 'Overview: 1 active', 'Overview: 2 active']) expect(lines()).toContain(line);
    expect(view.text()).toContain(', 1 day before this was read (running)');
    await view.press(LATEST); await view.settle(); expect(lines()).toContain('Spec of c1');
    await view.settle(() => app.dispatch({ type: 'pop' })); await view.settle(); expect(lines()).toContain('Campaigns that use this module: 1');
    await view.press(ALL); await view.settle(); expect(view.has('Open campaign c1, running')).toBe(true); expect(view.has('Open campaign c2, running')).toBe(true);
    await view.settle(() => app.dispatch({ type: 'pop' })); await view.settle(); expect(lines()).toContain(READINESS_TITLE);
  });
  it('offers only the project’s campaigns when no campaign uses the module', async () => {
    const { view, lines } = await hub({ [CAMPAIGNS]: { json: { campaigns: [] } } }); expect(lines()).toContain(TEXT.moduleNone); expect(view.has(LATEST)).toBe(false); expect(view.has(ALL)).toBe(true);
  });
  it('goes on after the app was in the background while it read which campaigns use the module', async () => {
    const { net, phase, view, lines } = await hub({ ...LISTED, ...ATTRIBUTED, 'GET /campaigns/c2': () => new Promise<Reply>(() => {}) }); expect(lines()).toContain(TEXT.moduleReading);
    await view.settle(() => phase('background')); expect(lines()).not.toContain(TEXT.moduleReading); expect(lines()).toContain('The module of 1 recent campaign has not been read yet.');
    Object.assign(net.routes, ATTRIBUTED); await view.settle(() => phase('active')); await view.settle(); expect(lines()).toContain('Campaigns that use this module: 1');
  });
});
