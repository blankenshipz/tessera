import assert from 'node:assert/strict';
import { test } from 'node:test';
import { areaDetails, bytes, createHealthView, credentialBanner, duration, groupAlerts } from '../health.mjs';
import { allText, viewFixture } from './view-fixture.mjs';

const health = (changes = {}) => ({ projection_at: 'now', alerts: [], credentials: { worst_state: 'ok', items: [] }, worker_enrollments: { items: [], omitted_count: 0 },
  backups: { status: 'healthy', age_seconds: 7200, freshness: 'fresh', last_success_at: 'then', scheduled: { enabled: true, status: 'up_to_date' } },
  disk_state: { level: 'ok', filesystems: [{ roles: ['state', 'backup_root'], free_bytes: 1024, total_bytes: 2048, level: 'ok' }], thresholds: {} }, ...changes });
const expiring = { provider_id: 'salad', reference: 'ref', state: 'warning', seconds_remaining: 7200 };

test('every server alert code lands in a named area, worst first, and unknown codes stay visible', () => {
  const areas = { credential_expired: 'credentials', worker_enrollment_expiring: 'worker_enrollments', worker_heartbeat_stale: 'workers', backup_stale: 'backups',
    scheduled_backup_failed: 'backups', disk_space_floor: 'disk', disk_pressure_prune_failed: 'disk', db_compaction_recommended: 'database', guardian_health_unavailable: 'guardian',
    runner_host_fault: 'runner', attempt_ledger_refused: 'runner', reconciliation_backlog: 'reconciliation', resource_budget_exhausted: 'budgets',
    operator_config_stale: 'configuration', storage_refs_held_after_restore: 'storage', brand_new: 'other' };
  for (const [code, id] of Object.entries(areas)) assert.equal(groupAlerts([{ code, severity: 'warning' }])[0].id, id, code);
  const groups = groupAlerts([{ code: 'backup_stale', severity: 'warning' }, { code: 'disk_space_floor', severity: 'critical' }, { code: 'backup_quarantined', severity: 'warning' }]);
  assert.deepEqual(groups.map(group => [group.id, group.severity, group.alerts.length]), [['disk', 'critical', 1], ['backups', 'warning', 2]]);
  assert.deepEqual(groupAlerts(undefined), []);
  assert.deepEqual(areaDetails('workers', { workers: { stale_count: 2, unknown_freshness_count: 0 } }), ['Stale workers: 2', 'Workers with unknown freshness: 0']);
});

test('the credential banner covers expiring, unusable and worker credentials only', () => {
  assert.equal(credentialBanner(health()), null);
  assert.equal(credentialBanner(health({ credentials: { items: [{ state: 'unknown' }] } })), null);
  assert.deepEqual(credentialBanner(health({ credentials: { items: [expiring] } })), { severity: 'warning', lines: ['Provider credential salad / ref expires in 2 hours.'] });
  for (const state of ['expired', 'revoked', 'version_mismatch']) assert.equal(credentialBanner(health({ credentials: { items: [expiring, { state }] } })).severity, 'critical');
  assert.match(credentialBanner(health({ worker_enrollments: { items: [{ credential_id: 'w1', severity: 'critical', seconds_remaining: 60 }] } })).lines[0], /w1 expires in 1 minutes/);
  assert.equal(credentialBanner(health({ credentials: { items: Array(7).fill(expiring) } })).lines.at(-1), '2 more in Operator health.');
  assert.equal(credentialBanner({ alerts: [{ code: 'credential_expired', severity: 'critical' }] }).severity, 'critical', 'an alert without items still shows');
  assert.equal(bytes(null), 'unknown'); assert.equal(bytes(1536), '1.5 KiB'); assert.equal(duration(null), 'an unknown time');
});

test('only the root owner reads health; other people and agents are told why', async () => {
  for (const identity of [{ role: 'human', kind: 'human_session' }, { role: 'agent', kind: 'agent' }]) {
    const ui = viewFixture(createHealthView, {}, identity); await ui.view.load(); await ui.view.refreshBanner();
    assert.equal(ui.calls.length, 0); assert.equal(ui.$('health-owner-only').hidden, false);
  }
});

test('health renders alerts, backup, disk and the banner', async () => {
  const ui = viewFixture(createHealthView, { operatorHealth: async () => health({ alerts: [{ code: 'credential_expiring', severity: 'warning' }], credentials: { items: [expiring] } }) });
  await ui.view.load();
  assert.match(allText(ui.$('health-alerts')), /warning: credential expiring.*salad/s); assert.match(allText(ui.$('health-backups')), /then \(2 hours ago\)/);
  assert.match(allText(ui.$('health-disk')), /state, backup_root 1.0 KiB 2.0 KiB/); assert.equal(ui.$('credential-banner').hidden, false);
  ui.view.clear({ keepBanner: true }); assert.equal(ui.$('credential-banner').hidden, false);
  ui.view.clear(); assert.equal(ui.$('credential-banner').hidden, true);
});

test('a failed banner read is visible without blocking, but a lost connection surfaces', async () => {
  const failing = status => ({ operatorHealth: async () => { throw new Error('refused'); }, status: async () => status });
  const ui = viewFixture(createHealthView, failing({ id: 'one' })); await ui.view.refreshBanner();
  assert.match(allText(ui.$('credential-banner')), /could not be read/); assert.equal(ui.$('credential-banner').hidden, false);
  await assert.rejects(viewFixture(createHealthView, failing(null)).view.refreshBanner(), /refused/);
  await assert.rejects(viewFixture(createHealthView, { operatorHealth: async () => ({}) }).view.load(), /did not return/);
});
