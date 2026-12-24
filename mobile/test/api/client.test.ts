import { describe, expect, it, vi } from 'vitest';
import { ARTIFACT_LIMIT, ControlClient, JSON_LIMIT, OWNER_AUTOMATION_LABEL, type Connection, type ResponseLike } from '../../src/api/client';
import { ApiError, MESSAGES, statusMessage } from '../../src/core/errors';
import { fakeClock, fakeFetch, makeToken, ORIGIN, OWNER, response, tick, type Handler, type Reply } from '../fakes';

const token = makeToken();
function setup(routes: Record<string, Reply | Handler> = {}, identity: Record<string, unknown> | null = { kind: 'human_session', role: 'human' }) {
  const net = fakeFetch(routes); const clock = fakeClock();
  const state = { generation: 1 }; const health: string[] = []; const unauthorized = vi.fn(); let ids = 0;
  const connection: Connection = { profileId: 'p', origin: ORIGIN, token, generation: 1, identity };
  const make = (fetchImpl = net.fetchImpl) => new ControlClient({ fetchImpl, newCommandId: () => `made-${++ids}`, setTimer: clock.setTimer, clearTimer: clock.clearTimer },
    { isCurrent: item => item.generation === state.generation, onUnauthorized: unauthorized, onHealth: (_connection, value) => { health.push(value); } });
  return { net, clock, state, health, unauthorized, connection, client: make(), make };
}
const failure = async (work: Promise<unknown>): Promise<ApiError> => {
  const error = await work.then(() => null, (reason: unknown) => reason);
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
};
/** Settles only when the test says so. */
function deferred() { let settle!: (reply: Reply) => void; const reply = new Promise<Reply>(resolve => { settle = resolve; }); return { settle, handler: () => reply }; }

describe('request headers', () => {
  it('sends only the credential and Accept on a read, whatever the identity', async () => {
    const { client, connection, net } = setup({ 'GET /x': { json: { a: 1 } } }, OWNER);
    expect(await client.get(connection, '/x?offset=0')).toEqual({ a: 1 });
    expect(net.calls[0]).toMatchObject({ url: `${ORIGIN}/x?offset=0`, method: 'GET', body: undefined });
    expect(net.calls[0]!.headers).toEqual({ Authorization: `Bearer ${token}`, Accept: 'application/json' });
  });
  it.each(['POST', 'PUT'] as const)('sends JSON and an idempotency key on %s', async method => {
    const { client, connection, net } = setup({ [`${method} /x`]: { json: {} } });
    await client.send(connection, method, '/x', { a: 1 }, 'key-1');
    expect(net.calls[0]!.headers).toEqual({ Authorization: `Bearer ${token}`, Accept: 'application/json', 'Content-Type': 'application/json', 'Idempotency-Key': 'key-1' });
    expect(net.calls[0]!.body).toEqual({ a: 1 });
  });
  it('labels commands of the root owner only', async () => {
    for (const [kind, label] of [['local_owner', OWNER_AUTOMATION_LABEL], ['human_session', undefined], ['agent_session', undefined]] as const) {
      const { client, connection, net } = setup({ 'POST /x': { json: {} } }, { kind });
      await client.send(connection, 'POST', '/x', {});
      expect(net.calls[0]!.headers['X-Tessera-Automation']).toBe(label);
    }
    expect(OWNER_AUTOMATION_LABEL).toBe('mobile-owner');
  });
  it('makes a key when none is given and refuses a bad one before sending', async () => {
    const { client, connection, net } = setup({ 'POST /x': { json: {} } });
    await client.send(connection, 'POST', '/x', {});
    expect(net.calls[0]!.headers['Idempotency-Key']).toBe('made-1');
    for (const key of ['', 'has space', 'a'.repeat(129), 'é']) expect((await failure(client.send(connection, 'POST', '/x', {}, key))).message).toBe(MESSAGES.commandKey);
    expect(net.calls).toHaveLength(1);
  });
  it('asks for redirects to fail and for no cookies', async () => {
    const { make, connection } = setup(); const seen = vi.fn(async () => response({ json: {} }));
    await make(seen).get(connection, '/x');
    expect(seen).toHaveBeenCalledWith(`${ORIGIN}/x`, expect.objectContaining({ redirect: 'error', credentials: 'omit' }));
  });
});

describe('refusals', () => {
  it.each([[400, 'invalid'], [401, 'unauthorized'], [403, 'forbidden'], [404, 'not_found'], [409, 'conflict'], [422, 'invalid'], [429, 'rate_limited'], [500, 'unavailable'], [503, 'unavailable']] as const)(
    'maps %i to %s with a closed message', async (status, kind) => {
      const { client, connection } = setup({ 'GET /x': { status, json: { detail: 'server secret' } }, 'POST /x': { status, json: { detail: 'server secret' } } });
      for (const error of [await failure(client.get(connection, '/x')), await failure(client.send(connection, 'POST', '/x', {}))]) {
        expect(error).toMatchObject({ kind, status, message: statusMessage(status) });
        expect(JSON.stringify(error)).not.toContain('server secret');
      }
    });
  it('reports 401 to the session once, and 403 never', async () => {
    const { client, connection, unauthorized } = setup({ 'GET /a': { status: 403 }, 'GET /b': { status: 401 } });
    await failure(client.get(connection, '/a')); expect(unauthorized).not.toHaveBeenCalled();
    await failure(client.get(connection, '/b')); expect(unauthorized).toHaveBeenCalledExactlyOnceWith(connection);
  });
  it('recognizes the browser-origin refusal by its exact sentence', async () => {
    const { client, connection } = setup({ 'GET /a': { status: 403, json: { detail: 'Browser origins are not accepted.' } }, 'GET /b': { status: 403, json: { detail: 'Browser origins are not accepted' } } });
    expect(await failure(client.get(connection, '/a'))).toMatchObject({ kind: 'origin_rejected', message: MESSAGES.originRejected });
    expect((await failure(client.get(connection, '/b'))).kind).toBe('forbidden');
  });
  it('keeps a well-formed code and drops anything else', async () => {
    const codes: [Reply, string | null][] = [[{ json: { code: 'trading_module_disabled' } }, 'trading_module_disabled'], [{ json: { code: 'Not A Code' } }, null], [{ json: { code: 'a'.repeat(65) } }, null],
      [{ json: { code: 7 } }, null], [{ json: null }, null], [{ json: [] }, null], [{ bytes: new TextEncoder().encode('<html>') }, null],
      [{ json: { code: 'fine', pad: 'x'.repeat(70 * 1024) } }, null], [{ json: { code: 'fine' }, headers: { 'content-length': '999999' } }, null]];
    for (const [reply, code] of codes) {
      const { client, connection } = setup({ 'GET /x': { status: 409, ...reply } });
      expect(await failure(client.get(connection, '/x'))).toMatchObject({ kind: 'conflict', code });
    }
  });
  it('never repeats the credential from a body or an exception', async () => {
    const { client, connection, make } = setup({ 'GET /x': { status: 500, json: { detail: token, code: token } } });
    const broken = make(async () => { throw new Error(`socket failed for Bearer ${token}`); });
    for (const error of [await failure(client.get(connection, '/x')), await failure(broken.get(connection, '/x')), await failure(broken.send(connection, 'POST', '/x', {}))]) {
      expect(`${error.message} ${String(error)} ${JSON.stringify(error)} ${error.stack}`).not.toContain(token);
      expect(error.cause).toBeUndefined();
    }
  });
  it('separates a lost read from a command with an unknown outcome', async () => {
    const { make, connection, health } = setup(); const client = make(async () => { throw new TypeError('offline'); });
    expect(await failure(client.get(connection, '/x'))).toMatchObject({ kind: 'network', message: MESSAGES.unavailable });
    expect(await failure(client.send(connection, 'POST', '/x', {}))).toMatchObject({ kind: 'unknown_outcome', message: MESSAGES.unknownOutcome });
    expect(health).toEqual(['offline', 'offline']);
  });
  it('treats an unreadable success as a protocol error for a read and unknown for a command', async () => {
    const reply = { bytes: new TextEncoder().encode('not json') };
    const { client, connection, health } = setup({ 'GET /x': reply, 'POST /x': reply });
    expect((await failure(client.get(connection, '/x'))).kind).toBe('protocol');
    expect((await failure(client.send(connection, 'POST', '/x', {}))).kind).toBe('unknown_outcome');
    expect(health).toEqual([]); // The server answered, so it is not offline.
  });
});

describe('cancellation and time', () => {
  it('times out reads and commands after 15 seconds', async () => {
    const { client, connection, clock, net } = setup({ 'GET /x': () => new Promise(() => {}), 'POST /x': () => new Promise(() => {}) });
    const read = failure(client.get(connection, '/x')); const command = failure(client.send(connection, 'POST', '/x', {}));
    await clock.advance(14999); expect(net.calls.map(call => call.signal.aborted)).toEqual([false, false]);
    await clock.advance(1);
    expect((await read).kind).toBe('timeout'); expect((await command).kind).toBe('unknown_outcome');
    expect(net.calls.map(call => call.signal.aborted)).toEqual([true, true]);
  });
  it('clears its timer when a request settles', async () => {
    const { client, connection, clock } = setup({ 'GET /x': { json: {} } });
    await client.get(connection, '/x'); await failure(client.get(connection, '/missing'));
    expect(clock.pending()).toBe(0);
  });
  it('stops for the caller and for abortAll without calling the server offline', async () => {
    const { client, connection, health } = setup({ 'GET /x': () => new Promise(() => {}) });
    const controller = new AbortController(); const one = failure(client.get(connection, '/x', { signal: controller.signal }));
    controller.abort(); expect(await one).toMatchObject({ kind: 'stale', message: MESSAGES.cancelled });
    const two = failure(client.get(connection, '/x')); client.abortAll(); expect((await two).kind).toBe('stale');
    expect(health).toEqual([]);
  });
  it('does not start when the caller already stopped', async () => {
    const { client, connection, net } = setup(); const controller = new AbortController(); controller.abort();
    expect((await failure(client.get(connection, '/x', { signal: controller.signal }))).kind).toBe('stale');
    expect(net.calls).toHaveLength(0);
  });
  it('drops a reply when the connection changed during the request or the body', async () => {
    const wait = deferred(); const { client, connection, state, health, unauthorized } = setup({ 'GET /x': wait.handler });
    const pending = failure(client.get(connection, '/x')); state.generation++; wait.settle({ status: 401 });
    expect(await pending).toMatchObject({ kind: 'stale', message: MESSAGES.stale }); expect(unauthorized).not.toHaveBeenCalled();

    const later = setup(); let finish!: () => void; const body = new Promise<void>(resolve => { finish = resolve; });
    const slow: ResponseLike = { ...response({ json: {} }), arrayBuffer: async () => { await body; return new TextEncoder().encode('{}').buffer as ArrayBuffer; } };
    const reading = failure(later.make(async () => slow).get(later.connection, '/x'));
    await tick(); later.state.generation++; finish();
    expect((await reading).kind).toBe('stale'); expect([...health, ...later.health]).toEqual([]);
  });
});

describe('bounds and redirects', () => {
  it.each([false, true])('refuses JSON over 4 MiB by header and by bytes (stream: %s)', async stream => {
    const big = new Uint8Array(JSON_LIMIT + 1).fill(32); const full = new Uint8Array(JSON_LIMIT).fill(32); full[0] = 49;
    const { client, connection } = setup({ 'GET /declared': { json: {}, headers: { 'content-length': String(JSON_LIMIT + 1) }, stream }, 'GET /actual': { bytes: big, stream }, 'GET /limit': { bytes: full, stream } });
    for (const path of ['/declared', '/actual']) expect(await failure(client.get(connection, path))).toMatchObject({ kind: 'too_large', message: MESSAGES.tooLarge });
    expect(await client.get(connection, '/limit')).toBe(1);
  });
  it('joins a body that arrives in chunks and stops reading past the limit', async () => {
    const { make, connection } = setup(); const encode = (text: string) => new TextEncoder().encode(text);
    const streamed = (chunks: Uint8Array[]) => { const cancel = vi.fn(async () => {}); let at = 0; const read = vi.fn(async () => (at < chunks.length ? { done: false, value: chunks[at++] } : { done: true }));
      return { cancel, read, reply: { ...response({}), body: { getReader: () => ({ read, cancel }) } } }; };
    expect(await make(async () => streamed([encode('{"a":'), encode('"é"}')]).reply).get(connection, '/x')).toEqual({ a: 'é' });
    const endless = streamed(Array.from({ length: 9 }, () => new Uint8Array(1024 * 1024)));
    expect((await failure(make(async () => endless.reply).get(connection, '/x'))).kind).toBe('too_large');
    expect(endless.read).toHaveBeenCalledTimes(5); expect(endless.cancel).toHaveBeenCalled();
  });
  it('refuses a followed redirect and a foreign final address', async () => {
    const { client, connection } = setup({ 'GET /a': { json: {}, redirected: true }, 'GET /b': { json: {}, url: 'https://evil.example.test/b' }, 'GET /c': { json: {}, url: `${ORIGIN}.evil.example.test/c` },
      'GET /d': { json: {}, url: `${ORIGIN}/d` } });
    for (const path of ['/a', '/b', '/c']) expect(await failure(client.get(connection, path))).toMatchObject({ kind: 'protocol', message: MESSAGES.redirected });
    expect(await client.get(connection, '/d')).toEqual({});
  });
  it('refuses a bad origin, credential or path before sending', async () => {
    const { client, connection, net } = setup();
    for (const origin of ['http://control.example.test', `${ORIGIN}/`, 'https://user@control.example.test', '']) await failure(client.get({ ...connection, origin }, '/x'));
    for (const bad of ['short', `sk-${token}`, `${token}\n`]) await failure(client.get({ ...connection, token: bad }, '/x'));
    for (const path of ['x', '//evil.example.test/x', '/a/../b', '/a/./b', '/a b', '/a#b', '/a\\b', '']) await failure(client.get(connection, path));
    expect(net.calls).toHaveLength(0);
  });
  it('returns artifact bytes with the digest header and its own size limit', async () => {
    const bytes = new Uint8Array([0, 255, 10]);
    const { client, connection, net } = setup({ 'GET /ok': { bytes, headers: { 'X-Tessera-Artifact-SHA256': 'abc' } }, 'GET /big': { bytes, headers: { 'content-length': String(ARTIFACT_LIMIT + 1) } } });
    expect(await client.bytes(connection, '/ok', ARTIFACT_LIMIT)).toEqual({ content: bytes, sha256: 'abc' });
    expect(net.calls[0]!.headers).toEqual({ Authorization: `Bearer ${token}` });
    expect(await failure(client.bytes(connection, '/big', ARTIFACT_LIMIT))).toMatchObject({ kind: 'too_large', message: MESSAGES.artifactTooLarge });
    expect((await failure(client.bytes(connection, '/ok', 2))).kind).toBe('too_large');
  });
});

describe('health', () => {
  it('lets only the newest request decide', async () => {
    const old = deferred(); const { client, connection, health } = setup({ 'GET /old': old.handler, 'GET /new': { json: {} } });
    const pending = failure(client.get(connection, '/old')); await client.get(connection, '/new');
    old.settle({ status: 503 }); await pending;
    expect(health).toEqual(['online']);
  });
  it.each([502, 503, 504])('reads %i as offline and other refusals as neither', async status => {
    const { client, connection, health } = setup({ 'GET /down': { status }, 'GET /no': { status: 409 } });
    await failure(client.get(connection, '/no')); expect(health).toEqual([]);
    await failure(client.get(connection, '/down')); expect(health).toEqual(['offline']);
  });
  it('ignores a candidate probe', async () => {
    const { client, connection, health } = setup({ 'GET /me': { json: {} } }, null);
    await client.get(connection, '/me'); await failure(client.get(connection, '/gone'));
    expect(health).toEqual([]);
  });
  it('checks liveness without a credential', async () => {
    const { client, net, make } = setup({ 'GET /health/live': { status: 400 } });
    expect(await client.live(ORIGIN)).toEqual({ reachable: true, status: 400 });
    expect(net.calls[0]!.headers).toEqual({ Accept: 'application/json' });
    expect(await make(async () => { throw new Error('down'); }).live(ORIGIN)).toEqual({ reachable: false, status: null });
  });
});
