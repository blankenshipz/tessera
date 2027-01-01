import assert from 'node:assert/strict';
import { test } from 'node:test';
import { activityView, approvalsView, mergePosture, POSTURE_APPROVALS, POSTURE_CALLS, POSTURE_GRANTS, postureStatus, scopeView, summarizeActivity, summarizeApprovals, summarizeScope } from '../mcp-hub-posture.mjs';

const NOW = Date.parse('2026-06-01T00:00:00Z');
const link = (changes = {}) => ({ connection_id: 'link_1', connector_id: 'conn_1', state: 'active', ...changes });
const grant = (changes = {}) => ({ grant_id: 'g', connection_id: 'link_1', connector_id: 'conn_1', status: 'active', expired: false, max_effect_class: 'read_only', allow_unattended: false, expires_at: '2026-09-01T00:00:00Z', ...changes });
const call = (outcome, changes = {}) => ({ call_id: 'c', outcome, started_at: '2026-05-01T00:00:00Z', finished_at: null, ...changes });
const links = (...list) => ({ list, more: false });
const scope = (grants, found = links(link()), rest = { next_offset: null }) => summarizeScope({ grants, ...rest }, found, NOW);
const JUNK = [null, undefined, 7, 'text', [], {}];
const textOf = ({ rows, notes }) => [...rows.map(row => row.join(' ')), ...notes].join('\n');

test('active grants are split by the most they may do, and the destructive ones are called out', () => {
  const found = scope([grant(), grant({ allow_unattended: true }), grant({ max_effect_class: 'write_idempotent' }), grant({ max_effect_class: 'write_external', allow_unattended: 'true' }), grant({ max_effect_class: 'destructive_or_financial' })]);
  assert.deepEqual([found.active, found.readOnly, found.canWrite, found.destructive, found.unattended, found.malformed], [5, 2, 3, 1, 1, 0]);
  const text = textOf(scopeView(found)); for (const part of [/Read-only 2/, /Can write or do more 3/, /destructive or financial 1/, /unattended use 1/]) assert.match(text, part);
  assert.doesNotMatch(text, /at least/);
});

test('expiry: soon within seven days, past it apart, and revoked grants are in no count', () => {
  const at = ms => new Date(NOW + ms).toISOString(); const week = 7 * 86400000;
  const found = scope([grant({ expires_at: at(1) }), grant({ expires_at: at(week) }), grant({ expires_at: at(week + 1) }), grant({ expires_at: at(0) }), grant({ expires_at: at(week), expired: true }),
    grant({ expires_at: undefined, expired: true }), grant({ status: 'revoked' }), grant({ revoked_at: at(-1) })]);
  assert.deepEqual([found.active, found.expiringSoon, found.expired, found.malformed], [3, 2, 3, 0]);
  assert.match(textOf(scopeView(found)), /Expire within 7 days 2\nPast their expiry, not revoked 3/);
});

test('a grant whose connection is not active is counted as unusable, and unknown connections are never guessed', () => {
  const grants = [grant(), grant({ connection_id: 'link_2' }), grant({ connection_id: 'link_3' }), grant({ connection_id: 'gone' }), grant({ connection_id: 'odd' }), grant({ connection_id: 'link_2', expired: true })];
  const found = scope(grants, links(link(), link({ connection_id: 'link_2', state: 'reauth_required' }), link({ connection_id: 'link_3', state: 'revoked' }), link({ connection_id: 'odd', state: 'new_state' }), null));
  assert.deepEqual([found.unusable, found.unlisted], [2, 2]); assert.match(textOf(scopeView(found)), /nothing is allowed now at least 2[\s\S]*2 active grant\(s\) use a connection that is not in the list/);
  const unread = scope(grants, null); assert.deepEqual([unread.unusable, unread.unlisted], [null, 0]); assert.match(textOf(scopeView(unread)), /nothing is allowed now not known/);
});

test('active grants are counted by connector, the largest first, and only by plain IDs', () => {
  const found = scope([grant({ connector_id: 'b' }), grant({ connector_id: 'a' }), grant({ connector_id: 'b' }), grant({ connector_id: 'b', expired: true }), grant({ connector_id: undefined }), grant({ connector_id: 'Ada <ada@example.com>' }), grant({ connector_id: '__proto__' })]);
  assert.deepEqual(found.connectors, [{ connectorId: 'b', active: 2 }, { connectorId: '__proto__', active: 1 }, { connectorId: 'a', active: 1 }, { connectorId: 'conn_1', active: 1 }, { connectorId: null, active: 1 }]);
});

test('next_offset decides whether more exist; without it a full page leaves that open', () => {
  for (const [summarize, name, limit, item, lines] of [[summarizeScope, 'grants', POSTURE_GRANTS, grant(), scopeView], [summarizeApprovals, 'approvals', POSTURE_APPROVALS, { approval_id: 'a' }, approvalsView], [summarizeActivity, 'calls', POSTURE_CALLS, call('succeeded'), activityView]]) {
    const full = Array(limit).fill(item);
    for (const [list, rest, partial] of [[[item], {}, false], [full, {}, true], [full, { next_offset: null }, false], [full, { next_offset: limit }, true], [[item], { next_offset: 1 }, true]]) {
      const found = summarize({ [name]: list, ...rest }); assert.equal(found.partial, partial, `${name} ${list.length} ${JSON.stringify(rest)}`);
      const text = textOf(lines(found)); assert.equal(/at least/.test(text), partial); assert.equal(/There are, or may be/.test(text), partial);
    }
  }
});

test('malformed records are counted as unrecognized and never crash; a reply without its list is a failed read', () => {
  const odd = [...JUNK, grant({ connection_id: 4 }), grant({ status: 'paused' }), grant({ max_effect_class: 'constructor' }), grant({ max_effect_class: undefined }), grant({ expires_at: 'later 5' }), grant({ expires_at: null })];
  const found = scope([grant(), ...odd]); assert.deepEqual([found.active, found.malformed], [1, odd.length]); assert.match(textOf(scopeView(found)), new RegExp(`${odd.length} grant record\\(s\\) could not be recognized`));
  assert.deepEqual(summarizeApprovals({ approvals: [...JUNK, { approval_id: 'a', status: 'denied' }, { approval_id: 'b', status: 'pending' }], next_offset: null }), { pending: 1, malformed: JUNK.length + 1, partial: false });
  const calls = summarizeActivity({ calls: [...JUNK, call('toString'), call(['refused']), call('refused')] }); assert.deepEqual([calls.total, calls.refused, calls.malformed], [1, 1, JUNK.length + 2]);
  for (const summarize of [summarizeScope, summarizeApprovals, summarizeActivity]) for (const reply of [null, undefined, 'x', {}, { grants: {}, approvals: 'x', calls: null }]) assert.throws(() => summarize(reply), /did not return/);
});

test('calls are counted by outcome, with the newest start or end as the latest activity', () => {
  const found = summarizeActivity({ calls: [call('succeeded', { finished_at: '2026-05-03T01:00:00+01:00' }), call('refused', { started_at: '2026-05-02T00:00:00Z' }), call('failed_definite'), call('outcome_unknown'), call('intent', { started_at: 'SECRET 9999' })], next_offset: null });
  assert.deepEqual(found, { total: 5, succeeded: 1, refused: 1, failed: 1, unknown: 1, started: 1, malformed: 0, partial: false, latest: '2026-05-03T00:00:00.000Z' });
  assert.match(textOf(activityView(summarizeActivity({ calls: [] }))), /Calls counted 0[\s\S]*Latest activity not recorded/);
});

test('no label, name, argument, result or secret of a record leaves the module', () => {
  const secret = { external_account_label: 'LEAK', owner_display_name: 'LEAK', connector_name: 'LEAK', args_preview: { text: 'LEAK' }, args_sha256: 'LEAK', result_sha256: 'LEAK', token: 'LEAK', tool_names: ['LEAK'], tool_name: 'LEAK', agent_principal_id: 'LEAK', revoke_reason: 'LEAK', refusal_code: 'LEAK' };
  const found = [scope([grant({ ...secret, connector_id: 'LEAK LEAK' }), { ...secret }], links(link({ ...secret, state: 'pending' }))), summarizeApprovals({ approvals: [{ ...secret, approval_id: 'LEAK' }, secret] }),
    summarizeActivity({ calls: [call('succeeded', { ...secret, call_id: 'LEAK', finished_at: 'LEAK' }), { ...secret, outcome: 'LEAK' }] })];
  const merged = mergePosture(null, { scope: found[0], approvals: found[1], activity: found[2] }, 'now');
  assert.doesNotMatch(JSON.stringify([merged, scopeView(found[0]), approvalsView(found[1]), activityView(found[2]), postureStatus(merged, true)]), /LEAK/);
});

test('a failed part keeps its earlier value marked as old, and a part that was not requested is neither old nor missing', () => {
  const fresh = { scope: scope([grant()]), approvals: summarizeApprovals({ approvals: [] }), activity: summarizeActivity({ calls: [] }) }; const now = { links: { readAt: 'one', old: false } };
  const first = mergePosture(null, fresh, 'one', now); assert.deepEqual([first.old, first.missing], [false, false]); assert.equal(postureStatus(first), 'Read at one.');
  const second = mergePosture(first, { ...fresh, approvals: undefined }, 'two', now); assert.deepEqual(second.approvals, { ...first.approvals, old: true }); assert.equal(second.scope.readAt, 'two'); assert.deepEqual([second.old, second.missing], [true, false]);
  const missing = mergePosture(null, { scope: fresh.scope }, 'one', now); assert.equal(missing.approvals, null); assert.equal(missing.missing, true);
  const person = mergePosture(first, { scope: fresh.scope, approvals: fresh.approvals }, 'two', { ...now, ownerOnly: true }); assert.equal(person.activity, null); assert.deepEqual([person.old, person.missing], [false, false]);
  assert.equal(mergePosture(null, fresh, 'two', { links: { readAt: 'one', old: true } }).old, true); assert.equal(mergePosture(null, { ...fresh, scope: scope([], null) }, 'two').missing, true);
  const empty = mergePosture(first, {}, 'two', { empty: true }); assert.deepEqual([empty.scope, empty.empty, empty.old, empty.missing], [null, true, false, false]);
});
