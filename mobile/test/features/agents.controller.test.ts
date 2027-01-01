import { describe, expect, it } from 'vitest';
import { AGENT, signedIn, type Handler, type Reply } from '../fakes';
const BASE = '/projects/proj1/agents'; const scout = { agent: 'scout', paused: false };
const setup = (routes: Record<string, Reply | Handler> = {}, identity?: Record<string, unknown>) => signedIn({ ...(identity ? { identity } : {}), routes: { [`GET ${BASE}`]: { json: { agents: [scout] } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } }, [`GET ${BASE}/scout`]: { json: scout },
  [`POST ${BASE}/scout/messages`]: { json: { message_id: 'm1' } }, ...Object.fromEntries(['pause', 'resume', 'stop'].map(verb => [`POST ${BASE}/scout/${verb}`, { json: { runs_stop_requested: ['r1', 'r2'] } }])), ...routes } });
const keys = (made: Awaited<ReturnType<typeof setup>>, route: string) => made.net.sent(route).map(call => call.headers['Idempotency-Key']);
describe('hosted agents', () => {
  it('asks the server nothing for a non-human identity', async () => { const { app, net } = await setup({}, AGENT); const before = net.calls.length; for (const work of [() => app.agents.load(), () => app.agents.open('scout'), () => app.agents.say('scout', 'x'), () => app.agents.loadLog('scout'), async () => app.agents.controlForm('scout', 'pause'), () => app.agents.answer({ run_id: 'r', question_id: 'q' }, 'x')]) await expect(work()).rejects.toThrow('person only'); expect(net.calls).toHaveLength(before); });
  it('answers one question', async () => {
    const ROUTE = 'POST /projects/proj1/agent-runs/r1/questions/q1/answer'; const { app, net } = await setup({ [ROUTE]: { json: {} } }); const question = { run_id: 'r1', question_id: 'q1' };
    await expect(app.agents.answer(question, ' ')).rejects.toThrow('Write an answer'); await expect(app.agents.answer({ run_id: 'r1' }, 'x')).rejects.toThrow('no usable identifier'); expect(await app.agents.answer(question, ' yes ')).toBe(true); expect(net.sent(ROUTE)[0]!.body).toEqual({ answer: 'yes' }); expect(app.workspace.notice.get()!.text).toContain('not an approval');
  });
  it('sends a repeated message as a new command but retries a failed one', async () => {
    const made = await setup(); const { app, net } = made; const ROUTE = `POST ${BASE}/scout/messages`; await app.agents.say('scout', 'go'); await app.agents.say('scout', 'go'); net.routes[ROUTE] = { status: 500 }; await expect(app.agents.say('scout', 'go')).rejects.toThrow(); net.routes[ROUTE] = { json: {} }; await app.agents.say('scout', 'go');
    const sent = keys(made, ROUTE); expect(sent).toHaveLength(4); expect(new Set(sent.slice(0, 3)).size).toBe(3); expect(sent[3]).toBe(sent[2]);
  });
  it.each(['pause', 'resume', 'stop'] as const)('requests %s with a reason', async verb => {
    const { app, net } = await setup({ [`GET ${BASE}/scout`]: { json: { ...scout, paused: verb === 'pause' } } }); const form = app.agents.controlForm('scout', verb); await expect(form.onSubmit({ reason: ' ' })).rejects.toThrow('Give a reason'); await form.onSubmit({ reason: ' why ' }); expect(net.sent(`POST ${BASE}/scout/${verb}`).map(call => call.body)).toEqual([{ reason: 'why' }]);
    expect(app.workspace.notice.get()!.text).toContain(`The ${verb} request for scout is recorded.`); expect(app.workspace.notice.get()!.text.includes('2 open run(s)')).toBe(verb === 'stop');
  });
  it('gives a pause after a resume its own key, and repeats a lost one under the same', async () => {
    const made = await setup(); const { app, net } = made; const PAUSE = `POST ${BASE}/scout/pause`; const send = (verb: 'pause' | 'resume') => app.agents.controlForm('scout', verb).onSubmit({ reason: 'rest' });
    net.routes[PAUSE] = { status: 500 }; await expect(send('pause')).rejects.toThrow(); net.routes[PAUSE] = { json: {} }; await send('pause'); net.routes[PAUSE] = { status: 500 }; await expect(send('pause')).rejects.toThrow(); await send('resume'); net.routes[PAUSE] = { json: {} }; await send('pause');
    const sent = keys(made, PAUSE); expect(sent).toHaveLength(4); expect(sent[1]).toBe(sent[0]); expect(new Set(sent).size).toBe(3);
  });
  it.each([false, true])('never reports a replayed pause as a success after a resume elsewhere (older control plane: %s)', async legacy => {
    let paused = false; let last: { cursor: number; kind: string } | null = null; let cursor = 0; let lose = true; const seen = new Set<string>(); const PAUSE = `POST ${BASE}/scout/pause`;
    const control = (kind: string) => { last = { cursor: ++cursor, kind }; paused = kind === 'paused'; }; const agent = () => ({ ...scout, paused, ...(legacy ? {} : { last_control: last }) });
    const made = await setup({ [`GET ${BASE}`]: () => ({ json: { agents: [agent()] } }), [`GET ${BASE}/scout`]: () => ({ json: agent() }), [PAUSE]: call => { const key = call.headers['Idempotency-Key']!; if (!seen.has(key)) { seen.add(key); control('paused'); } return lose ? { status: 500 } : { json: {} }; } });
    const { app } = made; const pause = () => app.agents.controlForm('scout', 'pause').onSubmit({ reason: 'rest' }); await app.agents.open('scout');
    await expect(pause()).rejects.toThrow(); if (!legacy) await expect(pause()).rejects.toThrow(); expect(new Set(keys(made, PAUSE)).size).toBe(1); expect(cursor).toBe(1);
    lose = false; control('resumed'); await pause(); if (legacy) { expect(paused).toBe(false); expect(app.workspace.notice.get()).toMatchObject({ error: true, text: expect.stringContaining('not paused') }); await pause(); }
    expect(paused).toBe(true); expect(app.workspace.notice.get()).toMatchObject({ error: false, text: expect.stringContaining('is recorded. The host') }); expect(new Set(keys(made, PAUSE)).size).toBe(2);
  });
  it.each(['readable', 'unreadable', 'legacy'])('stops a run that started after a lost stop when asked again (%s status)', async mode => {
    // Like the real control plane: a stop covers the runs open when it is recorded, and a replay repeats its answer.
    const STOP = `POST ${BASE}/scout/stop`; let open = ['r1']; let lose = true; let down = false; const stopped: string[] = []; const answers = new Map<string, string[]>();
    const read = (json: object) => () => (down ? { status: 503 } : { json }); const agent = { ...scout, get last_control() { return mode === 'legacy' ? undefined : answers.size ? { cursor: answers.size, kind: 'stop_requested' } : null; } };
    const made = await setup({ [`GET ${BASE}`]: read({ agents: [agent] }), [`GET ${BASE}/scout`]: read(agent), [STOP]: call => { const key = call.headers['Idempotency-Key']!; if (!answers.has(key)) { answers.set(key, open); stopped.push(...open); } return lose ? { status: 500 } : { json: { runs_stop_requested: answers.get(key) } }; } });
    const { app } = made; await app.agents.open('scout'); const form = app.agents.controlForm('scout', 'stop'); await expect(form.onSubmit({ reason: 'rest' })).rejects.toThrow(); expect(stopped).toEqual(['r1']);
    lose = false; open = ['r2']; down = mode === 'unreadable'; await form.onSubmit({ reason: 'rest' });
    expect(stopped).toEqual(['r1', 'r2']); expect(new Set(keys(made, STOP)).size).toBe(2); expect(app.workspace.notice.get()!.text).toContain('Stop requested for 1 open run(s)');
  });
  it('sends no second stop while one is on its way, also from a new sheet', async () => {
    const made = await setup(); const { app } = made; const STOP = `POST ${BASE}/scout/stop`; const first = app.agents.controlForm('scout', 'stop').onSubmit({ reason: 'rest' });
    const again = app.agents.controlForm('scout', 'stop'); await expect(again.onSubmit({ reason: 'rest' })).rejects.toThrow('still being sent'); await first; expect(keys(made, STOP)).toHaveLength(1);
    await again.onSubmit({ reason: 'rest' }); expect(new Set(keys(made, STOP)).size).toBe(2);
  });
  it('stops the later level reads when the project changes', async () => {
    const LEVEL = 'GET /projects/proj1/involvement'; const list = Array.from({ length: 6 }, (_item, index) => ({ agent: `a${index}`, paused: false })); const made = await setup({ [`GET ${BASE}`]: { json: { agents: list } } }); const { app, net } = made;
    net.routes[LEVEL] = () => { if (net.sent(LEVEL).length === 4) app.workspace.select({ id: 'proj2' }); return { json: { project_id: 'proj1', effective_level: 'autonomous', scopes: [] } }; };
    await app.agents.load().catch(() => {}); expect(net.sent(LEVEL)).toHaveLength(4); expect(app.agents.levels.get().size).toBe(0);
  });
  it('reads each level on its own, and an unread one fails nothing', async () => {
    const LEVEL = 'GET /projects/proj1/involvement'; const { app, net } = await setup({ [LEVEL]: { json: { project_id: 'proj1', effective_level: 'escalation', scopes: [] } } }); await app.agents.load(); expect(app.agents.levels.get().get('scout')).toMatchObject({ effective_level: 'escalation' }); expect(net.sent(LEVEL)[0]!.path).toContain('agent=scout');
    for (const reply of [{ status: 503 }, { json: { project_id: 'other', effective_level: 'autonomous' } }]) { net.routes[LEVEL] = reply; await app.agents.load(); expect(app.agents.levels.get().get('scout')).toBeNull(); }
    app.workspace.select({ id: 'proj2' }); expect(app.agents.levels.get().size).toBe(0);
  });
  it('refuses a control form that a newer one or another project replaced', async () => { const { app, net } = await setup(); const old = app.agents.controlForm('scout', 'stop'); app.agents.controlForm('scout', 'pause'); await expect(old.onSubmit({ reason: 'x' })).rejects.toThrow('no longer current'); const other = app.agents.controlForm('scout', 'stop'); app.workspace.select({ id: 'proj2' }); await expect(other.onSubmit({ reason: 'x' })).rejects.toThrow('no longer current'); expect(net.calls.every(call => call.method === 'GET')).toBe(true); });
  it('follows the log from its last cursor', async () => {
    let newest = 2; const LOG = `GET ${BASE}/scout/log`; const { app, net } = await setup({ [LOG]: call => { const after = Number(/after=(\d+)/.exec(call.path)![1]); return { json: { entries: Array.from({ length: newest - after }, (_item, index) => ({ line: `l${after + index + 1}` })), next_after: newest } }; } });
    await app.agents.loadLog('scout', { runId: 'r1' }); newest = 3; await app.agents.loadLog('scout'); expect(app.agents.log.get()).toMatchObject({ cursor: 3, complete: true, runId: 'r1', entries: [{ line: 'l1' }, { line: 'l2' }, { line: 'l3' }] });
    expect(net.sent(LOG).map(call => /after=\d+/.exec(call.path)![0])).toEqual(['after=0', 'after=2', 'after=2', 'after=3']); expect(net.sent(LOG).every(call => call.path.endsWith('&run_id=r1'))).toBe(true);
    await app.agents.loadLog('scout', { fresh: true }); expect(net.sent(LOG)[4]!.path).toBe(`${BASE}/scout/log?after=0&limit=200`);
  });
});
