/** Operator health view and the app-wide credential banner. Read-only: it reports what the
 * control plane observed and offers no repair action.
 */
import { createReads, shown, table } from './view-tools.mjs';

const AREAS = [
  ['credentials', 'Provider credentials', /^credential_/], ['worker_enrollments', 'Worker credentials', /^worker_enrollment_/],
  ['backups', 'Backups', /^(scheduled_)?backup_/], ['disk', 'Disk', /^disk_/], ['database', 'Database', /^db_/],
  ['workers', 'Workers', /^worker_/], ['guardian', 'Guardian', /^guardian_/], ['runner', 'Campaign runner', /^(runner_|attempt_ledger_)/],
  ['reconciliation', 'Reconciliation', /^reconciliation_/], ['budgets', 'Resource budgets', /^resource_budget_/],
  ['configuration', 'Operator configuration', /^operator_config_/], ['storage', 'Storage', /^storage_/],
];
const RANK = { critical: 2, warning: 1 };
const rank = severity => RANK[severity] ?? 0;
const BLOCKING = ['expired', 'revoked', 'version_mismatch'];

/** Alerts grouped by area, worst area first. An unknown code is kept under Other. */
export function groupAlerts(alerts) {
  const groups = new Map();
  for (const alert of Array.isArray(alerts) ? alerts : []) {
    const code = shown(alert?.code);
    const [id, title] = AREAS.find(([, , pattern]) => pattern.test(code)) ?? ['other', 'Other'];
    if (!groups.has(id)) groups.set(id, { id, title, severity: 'unknown', alerts: [] });
    const group = groups.get(id); const severity = shown(alert?.severity);
    group.alerts.push({ code, severity });
    if (rank(severity) >= rank(group.severity)) group.severity = severity;
  }
  for (const group of groups.values()) group.alerts.sort((left, right) => rank(right.severity) - rank(left.severity));
  return [...groups.values()].sort((left, right) => rank(right.severity) - rank(left.severity));
}

/** The recorded facts behind an area's alerts, without paths or commands. */
export function areaDetails(id, health) {
  const lines = [];
  const add = (label, value) => { if (value !== null && value !== undefined && value !== '') lines.push(`${label}: ${shown(value)}`); };
  if (id === 'credentials') for (const item of credentialProblems(health)) lines.push(item.text);
  if (id === 'worker_enrollments') for (const item of enrollmentProblems(health)) lines.push(item.text);
  if (id === 'workers') { add('Stale workers', health.workers?.stale_count); add('Workers with unknown freshness', health.workers?.unknown_freshness_count); }
  if (id === 'backups') { add('Backup status', health.backups?.status); add('Last failure', health.backups?.last_failure_code); add('Scheduled backup', health.backups?.scheduled?.status); add('Reason', health.backups?.scheduled?.reason); }
  if (id === 'disk') { add('Disk level', health.disk_state?.level); add('Pressure prune', health.backups?.scheduled?.disk_pressure?.status); }
  if (id === 'database') add('Reclaimable', bytes(health.database?.reclaimable_bytes));
  if (id === 'guardian') { add('Guardian status', health.guardian?.status); add('Reason', health.guardian?.reason); }
  if (id === 'runner') { add('Open attempt-ledger refusals', health.attempt_ledger?.open_refusal_count); add('Campaigns', health.attempt_ledger?.open_campaign_ids?.join(', ')); }
  if (id === 'reconciliation') { add('Open reconciliations', health.reconciliation?.open_count); add('Oldest opened', health.reconciliation?.oldest_opened_at); }
  if (id === 'budgets') for (const item of health.resource_budgets ?? []) if (item.status !== 'within_limit') lines.push(`Project ${item.project_id}: ${item.status}, ${item.remaining_cents} cents remaining`);
  if (id === 'configuration') { add('Changed files', health.operator_config?.stale_files?.join(', ')); add('Remedy', health.operator_config?.remedy); }
  return lines;
}

export function bytes(value) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 'unknown';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']; let size = value; let unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit++; }
  return `${unit ? size.toFixed(1) : size} ${units[unit]}`;
}

export function duration(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return 'an unknown time';
  const value = Math.abs(seconds);
  if (value >= 172800) return `${Math.floor(value / 86400)} days`;
  if (value >= 7200) return `${Math.floor(value / 3600)} hours`;
  return `${Math.floor(value / 60)} minutes`;
}

function credentialProblems(health) {
  return (health?.credentials?.items ?? []).filter(item => item.state === 'warning' || BLOCKING.includes(item.state)).map(item => {
    const name = [item.provider_id, item.profile, item.reference].filter(Boolean).join(' / ') || 'unnamed credential';
    const text = item.state === 'warning' ? `expires in ${duration(item.seconds_remaining)}` : item.state === 'expired' ? 'has expired'
      : item.state === 'revoked' ? 'was revoked' : 'does not match the pinned version';
    return { severity: item.state === 'warning' ? 'warning' : 'critical', text: `Provider credential ${name} ${text}.` };
  });
}

function enrollmentProblems(health) {
  return (health?.worker_enrollments?.items ?? []).filter(item => ['warning', 'critical', 'expired'].includes(item.severity)).map(item => ({
    severity: item.severity === 'warning' ? 'warning' : 'critical',
    text: `Worker credential ${shown(item.credential_id)} ${item.severity === 'expired' ? 'has expired' : `expires in ${duration(item.seconds_remaining)}`}.`,
  }));
}

/** Null when no provider or worker credential needs attention. `unknown` is not healthy, but
 * it is shown in the Health view only: a service without a credential store always reports it. */
export function credentialBanner(health) {
  const found = [...credentialProblems(health), ...enrollmentProblems(health)].sort((left, right) => rank(right.severity) - rank(left.severity));
  const omitted = health?.worker_enrollments?.omitted_count ?? 0;
  if (!found.length) {
    const alerts = (health?.alerts ?? []).filter(item => /^(credential|worker_enrollment)_/.test(item?.code ?? ''));
    if (!alerts.length) return null;
    return { severity: alerts.some(item => item.severity === 'critical') ? 'critical' : 'warning', lines: alerts.map(item => shown(item.code)) };
  }
  const lines = found.slice(0, 5).map(item => item.text);
  if (found.length > 5 || omitted) lines.push(`${found.length - lines.length + omitted} more in Operator health.`);
  return { severity: found[0].severity, lines };
}

export function createHealthView(tools) {
  const { api, $, element, recordFields, disclosure, scope, current, identity } = tools;
  const reads = createReads({ scope, current });
  // The route admits only the root owner credential; an enrolled person's session is refused.
  const isRootOwner = () => identity()?.kind === 'local_owner';

  function renderBanner(health) {
    const banner = credentialBanner(health); const box = $('credential-banner');
    box.hidden = !banner; box.replaceChildren();
    if (!banner) return;
    box.dataset.severity = banner.severity;
    box.append(element('strong', banner.severity === 'critical' ? 'Credentials need action' : 'Credentials expire soon'));
    for (const line of banner.lines) box.append(element('p', line));
  }

  function render(health) {
    const backups = health.backups ?? {}; const scheduled = backups.scheduled ?? {}; const disk = health.disk_state ?? {};
    $('health-status').textContent = `Observed ${shown(health.projection_at)}. ${health.alerts.length ? `${health.alerts.length} alert(s).` : 'No alerts.'}`;
    const groups = $('health-alerts'); groups.replaceChildren();
    for (const group of groupAlerts(health.alerts)) {
      const card = element('article', undefined, 'card health-area'); card.dataset.severity = group.severity;
      const list = element('ul');
      for (const alert of group.alerts) list.append(element('li', `${alert.severity}: ${alert.code.replaceAll('_', ' ')}`));
      card.append(element('span', group.severity, 'tag'), element('h3', group.title), list);
      for (const line of areaDetails(group.id, health)) card.append(element('p', line));
      groups.append(card);
    }
    const age = typeof backups.age_seconds === 'number' ? `${duration(backups.age_seconds)} ago` : 'age unknown';
    $('health-backups').replaceChildren(recordFields([['Status', shown(backups.status)], ['Last success', `${shown(backups.last_success_at)} (${age})`],
      ['Freshness', shown(backups.freshness)], ['Last failure', backups.last_failure_at ? `${backups.last_failure_at} · ${shown(backups.last_failure_code)}` : 'none recorded'],
      ['Scheduled backups', scheduled.enabled === undefined ? 'unknown' : scheduled.enabled ? 'enabled' : 'disabled'], ['Last scheduled result', shown(scheduled.status)],
      ['Quarantined in 7 days', shown(scheduled.quarantined_count_7d)]]), element('p', 'A recorded backup is not a tested restore.', 'muted'));
    $('health-disk').replaceChildren(recordFields([['Level', shown(disk.level)], ['Warn below', bytes(disk.thresholds?.warn_free_bytes)], ['Stop below', bytes(disk.thresholds?.floor_free_bytes)]]),
      table(element, 'Filesystems', ['Used for', 'Free', 'Total', 'Level'], (disk.filesystems ?? []).map(item => [(item.roles ?? []).join(', '), bytes(item.free_bytes), bytes(item.total_bytes), item.level])));
    const credentials = health.credentials?.items ?? []; const workers = health.worker_enrollments?.items ?? [];
    $('health-credentials').replaceChildren(
      credentials.length ? table(element, 'Provider credentials', ['Provider', 'Reference', 'State', 'Reason'], credentials.map(item => [item.provider_id, item.reference, item.state, item.reason])) : element('p', 'No provider reports a credential.', 'muted'),
      workers.length ? table(element, 'Worker credentials', ['Credential', 'Severity', 'Deadline', 'Reason'], workers.map(item => [item.credential_id, item.severity, item.deadline_at, item.reason])) : element('p', 'No active worker credentials.', 'muted'));
    $('health-raw').replaceChildren(disclosure('Complete health record', element('pre', JSON.stringify(health, null, 2))));
  }

  async function read() {
    const request = reads.begin('health');
    const health = await api.operatorHealth(request.connectionId);
    if (!request.live()) return null;
    if (!health || !Array.isArray(health.alerts)) throw new Error('The control plane did not return an operator health record.');
    renderBanner(health);
    return health;
  }

  return {
    async load() {
      $('health-owner-only').hidden = isRootOwner(); $('health-content').hidden = !isRootOwner();
      if (!isRootOwner()) return;
      $('health-status').textContent = 'Reading operator health; anything below may be stale.';
      try { const health = await read(); if (health) render(health); } catch (error) {
        $('health-status').textContent = 'Could not read operator health. Anything below may be stale.';
        throw error;
      }
    },
    /** Shell banner check. A health failure must not block opening a project, but a lost
     * connection still has to surface. */
    async refreshBanner() {
      if (!isRootOwner()) return;
      const started = scope();
      try { await read(); } catch (error) {
        if (!current(started)) return;
        if (await api.status() === null) throw error;
        const box = $('credential-banner'); box.dataset.severity = 'warning'; box.hidden = false;
        box.replaceChildren(element('strong', 'Credential health could not be read. Open Operator health to retry.'));
      }
    },
    clear({ keepBanner = false } = {}) {
      reads.cancel();
      for (const id of ['health-alerts', 'health-backups', 'health-disk', 'health-credentials', 'health-raw']) $(id).replaceChildren();
      $('health-status').textContent = '';
      if (!keepBanner) { $('credential-banner').hidden = true; $('credential-banner').replaceChildren(); }
    },
    availability() {},
  };
}
