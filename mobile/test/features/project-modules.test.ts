import { describe, expect, it } from 'vitest';
import { GUIDANCE, MODULE_IN_USE, moduleChoices, moduleGuidance, moduleOptions, MODULES_HELP, MODULES_UNREADABLE, NO_MODULES, projectBody, projectFields, projectModuleRows, projectUsesTrading, serverListNewer } from '../../src/features/projects/modules';
import { initialValues } from '../../src/ui/form';
import { refusalMessage, statusMessage } from '../../src/core/errors';
import { desktop, hasDesktop } from '../desktop';
import { signedIn, type Reply } from '../fakes';

const trading = { module_id: 'tessera.trading', installed: true, enabled: true };
const robotics = { module_id: 'tessera.robotics', installed: true, enabled: false };
const SERVER = { modules: [trading, robotics, { module_id: 'tessera.materials', installed: false, enabled: false }] };

describe('new project form', () => {
  it('lists installed modules and marks those that are not enabled', () => {
    expect(moduleOptions(moduleChoices(SERVER))).toEqual([{ value: 'tessera.trading', label: 'Trading', disabled: false }, { value: 'tessera.robotics', label: 'Robotics (Not enabled on this server)', disabled: true }]);
  });
  it('offers nothing for an unreadable reply', () => { for (const reply of [null, {}, { modules: 'x' }, { modules: [null, { installed: true }] }]) expect(moduleChoices(reply)).toEqual([]); });
  it('starts with no module and the hands-on level', () => {
    const fields = projectFields(moduleChoices(SERVER)); expect(initialValues({ title: '', submit: '', fields, onSubmit: async () => {} })).toEqual({ name: '', modules: '', involvement_level: 'hands_on' });
    expect(fields[1]!.help).toBe(MODULES_HELP); expect(projectFields([])[1]!.help).toBe(NO_MODULES); expect(projectFields(null)[1]!.help).toBe(MODULES_UNREADABLE);
  });
  it('sends the chosen modules that are enabled, and the level', () => {
    expect(projectBody({ name: 'A', modules: 'tessera.trading\ntessera.robotics', involvement_level: 'escalation' }, moduleChoices(SERVER))).toEqual({ name: 'A', modules: ['tessera.trading'], involvement_level: 'escalation' });
    expect(projectBody({ name: 'A' }, [])).toEqual({ name: 'A', modules: [], involvement_level: 'hands_on' });
  });
  it.each<[string, Reply, unknown]>([['a failed read', { status: 500 }, null], ['an unusable reply', { json: {} }, null], ['an empty list', { json: { modules: [] } }, []]])('tells %s apart', async (_name, reply, choices) => {
    const { app } = await signedIn({ routes: { 'GET /modules': reply } }); expect(await app.projects.loadChoices()).toEqual(choices);
  });
  it('creates a project when the modules could not be read', async () => {
    const { app, net } = await signedIn({ routes: { 'POST /projects': { json: { id: 'new1', name: 'New' } }, 'GET /projects': { json: { projects: [] } } } });
    await app.projects.createForm(() => {}, null).onSubmit({ name: 'New' }); expect(net.sent('POST /projects')[0]!.body).toMatchObject({ name: 'New', modules: [] });
  });
});

describe('modules of a project', () => {
  it('knows whether Trading is used', () => { expect(projectUsesTrading({ modules: [trading] })).toBe(true); expect(projectUsesTrading({ modules: [robotics] })).toBe(false); expect(projectUsesTrading(null)).toBe(false); });
  it('lists installed modules, then used ones the server lacks', () => {
    const rows = projectModuleRows(SERVER, { modules: [{ ...robotics, revision: 3 }, { module_id: 'demo.gone', installed: false, enabled: false, revision: 1 }] });
    expect(rows.map(row => [row.id, row.active, row.available, row.note, row.revision])).toEqual([['tessera.trading', false, true, '', null], ['tessera.robotics', true, false, 'Not enabled on this server', 3], ['demo.gone', true, false, 'Not installed on this server', 1]]);
  });
  it('takes the state of a module in use from the newer list', () => {
    const on = { ...robotics, enabled: true }; const state = (server: unknown[], used: unknown, serverNewer: boolean) => projectModuleRows({ modules: server }, { modules: [used] }, { serverNewer }).map(row => [row.id, row.active, row.available, row.note]);
    expect(state([trading, on], robotics, false)).toEqual([['tessera.trading', false, true, ''], ['tessera.robotics', true, false, 'Not enabled on this server']]);
    expect(state([on], { ...robotics, installed: false }, false)).toEqual([['tessera.robotics', true, false, 'Not installed on this server']]);
    expect(state([robotics], on, true)).toEqual([['tessera.robotics', true, false, 'Not enabled on this server']]);
    expect(state([], on, true)).toEqual([['tessera.robotics', true, false, 'Not installed on this server']]);
  });
  it('knows which list was read last', () => {
    const at = (loadedAt: number, error: string | null = null) => ({ value: {}, error, loadedAt });
    expect(serverListNewer(at(1), at(1, 'x'))).toBe(true); expect(serverListNewer(at(1, 'x'), at(1))).toBe(false);
    expect(serverListNewer(at(1, 'x'), at(2, 'x'))).toBe(false); expect(serverListNewer(at(2, 'x'), at(1, 'x'))).toBe(true);
    expect(serverListNewer({ ...at(2), value: null }, at(1, 'x'))).toBe(false);
  });
  it('explains a refused removal and reads the list again', async () => {
    const { app, net } = await signedIn({ routes: { 'GET /projects/proj1/modules': { json: { modules: [{ ...trading, revision: 1 }] } }, 'DELETE /projects/proj1/modules/tessera.trading': { status: 409, json: { code: 'module_in_use_by_active_campaigns' } } } });
    const [row] = projectModuleRows(null, { modules: [{ ...trading, revision: 1 }] }); await expect(app.projects.modules.change(row!)).rejects.toThrow(MODULE_IN_USE);
    expect(net.sent('GET /projects/proj1/modules')).toHaveLength(1); expect(app.projects.modules.used.get().value!.modules).toHaveLength(1);
  });
  it('sends a new command after a lost answer and after a later change', async () => {
    const add = 'POST /projects/proj1/modules/tessera.trading/activate'; const { app, net } = await signedIn({ routes: { 'GET /projects/proj1/modules': { json: { modules: [] } }, [add]: { status: 503 }, 'DELETE /projects/proj1/modules/tessera.trading': { json: {} } } });
    const [off] = projectModuleRows(SERVER, null); const { modules } = app.projects; await expect(modules.change(off!)).rejects.toThrow(); await app.session.refreshRecovery();
    await expect(modules.change(off!)).rejects.toThrow(); await app.session.refreshRecovery(); net.routes[add] = { json: {} };
    await modules.change({ ...off!, active: true, revision: 1 }); await modules.change(off!);
    const keys = net.sent(add).map(call => JSON.stringify(call.headers)); expect(keys).toHaveLength(3); expect(new Set(keys).size).toBe(3);
  });
  it('keeps a confirmed removal when the list cannot be read again', async () => {
    const list = 'GET /projects/proj1/modules'; const { app, net } = await signedIn({ routes: { [list]: { json: { modules: [{ ...trading, revision: 1 }] } }, 'DELETE /projects/proj1/modules/tessera.trading': { json: {} } } });
    const { modules } = app.projects; await modules.loadUsed(); const [row] = projectModuleRows(SERVER, modules.used.get().value); net.routes[list] = { status: 500 };
    await modules.change(row!); expect(modules.used.get().error).not.toBeNull(); expect(projectUsesTrading(modules.used.get().value)).toBe(false);
  });
  it('keeps a confirmed addition when the list cannot be read again', async () => {
    const list = 'GET /projects/proj1/modules'; const { app, net } = await signedIn({ routes: { [list]: { json: { modules: [] } }, 'POST /projects/proj1/modules/tessera.trading/activate': { json: {} } } });
    const { modules } = app.projects; await modules.loadUsed(); const [row] = projectModuleRows(SERVER, modules.used.get().value); net.routes[list] = { status: 500 };
    await modules.change(row!); expect(modules.used.get().error).not.toBeNull(); expect(projectUsesTrading(modules.used.get().value)).toBe(true);
  });
  it.each<[number, boolean]>([[500, true], [503, true], [403, false], [404, false]])('after a %i, keeps the last list: %s', async (status, kept) => {
    const list = 'GET /projects/proj1/modules'; const { app, net } = await signedIn({ routes: { [list]: { json: { modules: [trading] } } } });
    const { modules } = app.projects; await modules.loadUsed(); net.routes[list] = { status }; await expect(modules.loadUsed()).rejects.toThrow();
    expect(modules.used.get().value !== null).toBe(kept); expect(modules.used.get().error).toBe(statusMessage(status));
  });
  it('names a module refusal only for its own code', () => {
    expect(refusalMessage(409, 'module_not_activated_on_project')).toContain('Domain modules'); expect(refusalMessage(400, 'module_not_installed')).toContain('not installed');
    for (const code of [null, 'idempotency_conflict', 'module_not_installed']) expect(refusalMessage(409, code)).toBe(statusMessage(409));
  });
  it('says who can enable a module that is disabled on the server', () => {
    expect(refusalMessage(409, 'module_disabled_on_server')).toBe('This campaign needs a domain module that is not enabled on this server. The owner can enable it on the Modules page, then try again.');
    expect(refusalMessage(400, 'module_disabled_on_server')).toBe(statusMessage(400));
  });
  it.skipIf(!hasDesktop)('gives the same guidance as desktop/project-create.mjs', async () => {
    const original = await desktop('project-create.mjs'); expect(GUIDANCE).toEqual(original.GUIDANCE);
    for (const server of [SERVER, null]) for (const used of [[], [trading, robotics], [{ module_id: 'tessera.materials', installed: false }, { module_id: 'tessera.worldsim', installed: true, enabled: true }]]) for (const serverNewer of [false, true]) {
      const rows = projectModuleRows(server, { modules: used }, { serverNewer }); expect(rows).toEqual(original.projectModuleRows(server, { modules: used }, { serverNewer }));
      for (const row of rows) expect(moduleGuidance(row)).toBe(original.moduleGuidance(row));
    }
  });
});
