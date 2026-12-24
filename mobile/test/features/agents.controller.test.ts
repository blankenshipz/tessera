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
    const { app, net } = await setup(); const form = app.agents.controlForm('scout', verb); await expect(form.onSubmit({ reason: ' ' })).rejects.toThrow('Give a reason'); await form.onSubmit({ reason: ' why ' }); expect(net.sent(`POST ${BASE}/scout/${verb}`).map(call => call.body)).toEqual([{ reason: 'why' }]);
    expect(app.workspace.notice.get()!.text).toContain(`The ${verb} request for scout is recorded.`); expect(app.workspace.notice.get()!.text.includes('2 open run(s)')).toBe(verb === 'stop');
  });
  it('refuses a control form that a newer one or another project replaced', async () => { const { app, net } = await setup(); const old = app.agents.controlForm('scout', 'stop'); app.agents.controlForm('scout', 'pause'); await expect(old.onSubmit({ reason: 'x' })).rejects.toThrow('no longer current'); const other = app.agents.controlForm('scout', 'stop'); app.workspace.select({ id: 'proj2' }); await expect(other.onSubmit({ reason: 'x' })).rejects.toThrow('no longer current'); expect(net.calls.every(call => call.method === 'GET')).toBe(true); });
  it('follows the log from its last cursor', async () => {
    let newest = 2; const LOG = `GET ${BASE}/scout/log`; const { app, net } = await setup({ [LOG]: call => { const after = Number(/after=(\d+)/.exec(call.path)![1]); return { json: { entries: Array.from({ length: newest - after }, (_item, index) => ({ line: `l${after + index + 1}` })), next_after: newest } }; } });
    await app.agents.loadLog('scout', { runId: 'r1' }); newest = 3; await app.agents.loadLog('scout'); expect(app.agents.log.get()).toMatchObject({ cursor: 3, complete: true, runId: 'r1', entries: [{ line: 'l1' }, { line: 'l2' }, { line: 'l3' }] });
    expect(net.sent(LOG).map(call => /after=\d+/.exec(call.path)![0])).toEqual(['after=0', 'after=2', 'after=2', 'after=3']); expect(net.sent(LOG).every(call => call.path.endsWith('&run_id=r1'))).toBe(true);
    await app.agents.loadLog('scout', { fresh: true }); expect(net.sent(LOG)[4]!.path).toBe(`${BASE}/scout/log?after=0&limit=200`);
  });
});
