import type { HealthAlert } from '../../api/types';
import { shown } from '../../core/format';

/** Ports of the pure functions in desktop/health.mjs; tests compare the two. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Loose = any;
const AREAS: [string, string, RegExp][] = [
  ['credentials', 'Provider credentials', /^credential_/], ['worker_enrollments', 'Worker credentials', /^worker_enrollment_/],
  ['backups', 'Backups', /^(scheduled_)?backup_/], ['disk', 'Disk', /^disk_/], ['database', 'Database', /^db_/],
  ['workers', 'Workers', /^worker_/], ['guardian', 'Guardian', /^guardian_/], ['runner', 'Campaign runner', /^(runner_|attempt_ledger_)/],
  ['reconciliation', 'Reconciliation', /^reconciliation_/], ['budgets', 'Resource budgets', /^resource_budget_/],
  ['configuration', 'Operator configuration', /^operator_config_/], ['storage', 'Storage', /^storage_/],
];
const RANK: Record<string, number> = { critical: 2, warning: 1 };
const rank = (severity: string) => RANK[severity] ?? 0;
const BLOCKING = ['expired', 'revoked', 'version_mismatch'];

/** Alerts grouped by area, worst area first. An unknown code is kept under Other. */
export interface AlertGroup { id: string; title: string; severity: string; alerts: { code: string; severity: string }[] }
export function groupAlerts(alerts: HealthAlert[] | null | undefined): AlertGroup[] {
  const groups = new Map<string, AlertGroup>();
  for (const alert of Array.isArray(alerts) ? alerts : []) {
    const code = shown(alert?.code);
    const [id, title] = AREAS.find(([, , pattern]) => pattern.test(code)) ?? ['other', 'Other'];
    if (!groups.has(id)) groups.set(id, { id, title, severity: 'unknown', alerts: [] });
    const group = groups.get(id)!; const severity = shown(alert?.severity);
    group.alerts.push({ code, severity });
    if (rank(severity) >= rank(group.severity)) group.severity = severity;
  }
  for (const group of groups.values()) group.alerts.sort((left, right) => rank(right.severity) - rank(left.severity));
  return [...groups.values()].sort((left, right) => rank(right.severity) - rank(left.severity));
}

/** The recorded facts behind an area's alerts, without paths or commands. */
export function areaDetails(id: string, health: Loose): string[] {
  const lines: string[] = [];
  const add = (label: string, value: unknown) => { if (value !== null && value !== undefined && value !== '') lines.push(`${label}: ${shown(value)}`); };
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

export function bytes(value: unknown): string {
  if (typeof value !== 'number' || !Number.isFinite(value)) return 'unknown';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']; let size = value; let unit = 0;
  while (size >= 1024 && unit < units.length - 1) { size /= 1024; unit++; }
  return `${unit ? size.toFixed(1) : size} ${units[unit]}`;
}

export function duration(seconds: unknown): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return 'an unknown time';
  const value = Math.abs(seconds);
  if (value >= 172800) return `${Math.floor(value / 86400)} days`;
  if (value >= 7200) return `${Math.floor(value / 3600)} hours`;
  return `${Math.floor(value / 60)} minutes`;
}

interface Problem { severity: 'warning' | 'critical'; text: string }
function credentialProblems(health: Loose): Problem[] {
  return (health?.credentials?.items ?? []).filter((item: Loose) => item.state === 'warning' || BLOCKING.includes(item.state)).map((item: Loose) => {
    const name = [item.provider_id, item.profile, item.reference].filter(Boolean).join(' / ') || 'unnamed credential';
    const text = item.state === 'warning' ? `expires in ${duration(item.seconds_remaining)}` : item.state === 'expired' ? 'has expired'
      : item.state === 'revoked' ? 'was revoked' : 'does not match the pinned version';
    return { severity: item.state === 'warning' ? 'warning' : 'critical', text: `Provider credential ${name} ${text}.` };
  });
}

function enrollmentProblems(health: Loose): Problem[] {
  return (health?.worker_enrollments?.items ?? []).filter((item: Loose) => ['warning', 'critical', 'expired'].includes(item.severity)).map((item: Loose) => ({
    severity: item.severity === 'warning' ? 'warning' : 'critical',
    text: `Worker credential ${shown(item.credential_id)} ${item.severity === 'expired' ? 'has expired' : `expires in ${duration(item.seconds_remaining)}`}.`,
  }));
}

/** Null when no provider or worker credential needs attention. `unknown` is not healthy, but
 * it is shown in the Health view only: a service without a credential store always reports it. */
export interface Banner { severity: 'warning' | 'critical'; lines: string[] }
export function credentialBanner(health: Loose): Banner | null {
  const found = [...credentialProblems(health), ...enrollmentProblems(health)].sort((left, right) => rank(right.severity) - rank(left.severity));
  const omitted = health?.worker_enrollments?.omitted_count ?? 0;
  if (!found.length) {
    const alerts = (health?.alerts ?? []).filter((item: Loose) => /^(credential|worker_enrollment)_/.test(item?.code ?? ''));
    if (!alerts.length) return null;
    return { severity: alerts.some((item: Loose) => item.severity === 'critical') ? 'critical' : 'warning', lines: alerts.map((item: Loose) => shown(item.code)) };
  }
  const lines = found.slice(0, 5).map(item => item.text);
  if (found.length > 5 || omitted) lines.push(`${found.length - lines.length + omitted} more in Operator health.`);
  return { severity: found[0]!.severity, lines };
}
