import { expect, it } from 'vitest';
import { Root } from '../../App';
import { GUIDANCE, MODULE_IN_USE, MODULES_UNREADABLE, NO_MODULES } from '../../src/features/projects/modules';
import { AGENT, harness, PROJECT, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const USED = 'GET /projects/proj1/modules'; const REMOVE = 'DELETE /projects/proj1/modules/tessera.trading';
const trading = { module_id: 'tessera.trading', installed: true, enabled: true }; const robotics = { module_id: 'tessera.robotics', installed: true, enabled: false };
async function start(routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) {
  const made = harness({ ...(identity ? { identity } : {}), routes: { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /modules': { json: { modules: [trading, robotics] } }, [USED]: { json: { modules: [] } }, ...routes } });
  await made.connect(); return { ...made, view: await render(<Root app={made.app} />) };
}

it('asks for modules and involvement when creating a project', async () => {
  const { net, view } = await start({ 'POST /projects': { json: PROJECT } }); await view.press('New project');
  expect(view.button('Domain modules: Robotics (Not enabled on this server)').props.disabled).toBe(true); expect(view.text()).toContain('Leave all unchecked');
  await view.type('Project name', 'Optics'); await view.press('Domain modules: Trading'); await view.press('Involvement level: Autonomous: signed delegations decide within their limits'); await view.press('Create project');
  expect(net.sent('POST /projects')[0]!.body).toEqual({ name: 'Optics', modules: ['tessera.trading'], involvement_level: 'autonomous' });
});
it('opens the form when the modules cannot be read', async () => { const { app, view } = await start({ 'GET /modules': { status: 500 } }); await view.press('New project'); expect(view.text()).toContain(MODULES_UNREADABLE); expect(view.text()).not.toContain(NO_MODULES); expect(view.has('Create project')).toBe(true); expect(app.workspace.notice.get()).toBeNull(); });
it('says when the server has no modules', async () => { const { view } = await start({ 'GET /modules': { json: { modules: [] } } }); await view.press('New project'); expect(view.text()).toContain(NO_MODULES); expect(view.text()).not.toContain(MODULES_UNREADABLE); });
it('opens Trading from a project that uses it', async () => { const { app, view } = await start({ [USED]: { json: { modules: [trading] } } }); await view.press('Open project Optics'); await view.press('Trading'); expect(app.nav.get().tabs.workspace.at(-1)).toEqual({ name: 'trading' }); });
it.each<[string, Record<string, Reply>]>([['does not use it', {}], ['cannot be read', { [USED]: { status: 500 } }], ['uses it on a server without it', { [USED]: { json: { modules: [trading] } }, 'GET /modules': { json: { modules: [{ ...trading, enabled: false }] } } }]])('hides Trading when the project %s', async (_name, routes) => {
  const { app, view } = await start(routes); await view.press('Open project Optics'); expect(view.has('Domain modules')).toBe(true); expect(view.has('Trading')).toBe(false); expect(app.workspace.notice.get()).toBeNull();
});
it('keeps Trading through a failed read until the server says otherwise, and only for its project', async () => {
  const { app, net, view } = await start({ [USED]: { json: { modules: [trading] } }, 'GET /projects/proj2/modules': { status: 500 } }); await view.press('Open project Optics'); expect(view.has('Trading')).toBe(true);
  const read = () => view.settle(() => app.projects.modules.loadUsed().catch(() => {}));
  net.routes[USED] = { status: 500 }; await read(); expect(app.projects.modules.used.get().error).not.toBeNull(); expect(view.has('Trading')).toBe(true);
  net.routes[USED] = { json: { modules: [] } }; await read(); expect(view.has('Trading')).toBe(false);
  net.routes[USED] = { json: { modules: [trading] } }; await read(); expect(view.has('Trading')).toBe(true);
  await view.settle(() => app.workspace.select({ ...PROJECT, id: 'proj2', name: 'Second' })); await read(); expect(app.projects.modules.used.get().error).not.toBeNull(); expect(view.has('Trading')).toBe(false);
});
it('adds and removes a module, and updates the project', async () => {
  const { app, net, view } = await start({ 'POST /projects/proj1/modules/tessera.trading/activate': { json: {} }, [REMOVE]: { status: 409, json: {} } }); await view.press('Open project Optics'); await view.press('Domain modules');
  expect(view.text()).toContain('Not active on this project · Not enabled on this server'); expect(view.hosts('Pressable').filter(node => node.props.accessibilityLabel === 'Add to project')).toHaveLength(1);
  net.routes[USED] = { json: { modules: [{ ...trading, revision: 1 }] } }; await view.press('Add to project'); expect(view.text()).toContain('Active on this project');
  await view.press('Remove from project'); expect(view.text()).toContain(MODULE_IN_USE);
  await view.settle(() => app.dispatch({ type: 'pop' })); expect(view.has('Trading')).toBe(true); await view.press('Domain modules');
  net.routes[REMOVE] = { json: {} }; net.routes[USED] = { json: { modules: [] } }; await view.press('Remove from project'); expect(view.has('Remove from project')).toBe(false);
  await view.settle(() => app.dispatch({ type: 'pop' })); expect(view.has('Trading')).toBe(false);
});
it('is read-only for an agent', async () => { const { view } = await start({ [USED]: { json: { modules: [trading] } } }, AGENT); await view.press('Open project Optics'); await view.press('Domain modules'); expect(view.text()).toContain('Active on this project'); expect(view.text()).toContain('but not change them'); expect(view.has('Remove from project')).toBe(false); });
it('explains an active module without its own screen, and keeps its card through an outage', async () => {
  const used = { ...robotics, enabled: true, revision: 1 }; const { app, net, view } = await start({ [USED]: { json: { modules: [used] } }, 'GET /modules': { json: { modules: [trading, used] } } });
  await view.press('Open project Optics'); await view.press('Domain modules'); expect(view.text()).toContain(GUIDANCE.campaigns); expect(view.text()).toContain(GUIDANCE.inactive);
  net.routes[USED] = { status: 500 }; net.routes['GET /modules'] = { status: 500 }; await view.settle(() => app.projects.modules.load().catch(() => {}));
  expect(view.text()).toContain('Robotics'); expect(view.text()).toContain('Trading'); expect(view.text()).toContain('may be out of date'); expect(view.text()).not.toContain('Only those this project uses');
  expect(view.has('Try again')).toBe(true); expect(view.has('Remove from project')).toBe(false); expect(view.has('Add to project')).toBe(false);
  net.routes[USED] = { status: 403 }; await view.settle(() => app.projects.modules.load().catch(() => {})); expect(view.text()).not.toContain('Robotics');
});
it('takes the state of a module from the project when only the server list fails, and adds nothing until it is read', async () => {
  const on = { ...robotics, enabled: true, revision: 1 }; const { app, net, view } = await start({ [USED]: { json: { modules: [on] } }, 'GET /modules': { json: { modules: [trading, on] } } });
  const read = () => view.settle(() => app.projects.modules.load().catch(() => {}));
  await view.press('Open project Optics'); await view.press('Domain modules'); expect(view.text()).toContain(GUIDANCE.campaigns); expect(view.has('Add to project')).toBe(true);
  net.routes['GET /modules'] = { status: 500 }; net.routes[USED] = { json: { modules: [{ ...on, enabled: false }] } }; await read();
  expect(view.text()).toContain('Active on this project · Not enabled on this server'); expect(view.text()).not.toContain(GUIDANCE.campaigns); expect(view.text()).toContain('Trading');
  expect(view.has('Remove from project')).toBe(true); expect(view.has('Add to project')).toBe(false); expect(view.text()).toContain('none can be added');
  net.routes['GET /modules'] = { json: { modules: [trading, on] } }; net.routes[USED] = { status: 500 }; await read();
  expect(view.text()).toContain(GUIDANCE.campaigns); expect(view.has('Remove from project')).toBe(false);
});
