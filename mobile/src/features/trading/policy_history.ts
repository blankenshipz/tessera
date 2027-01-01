/** The Policy & change history card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isPolicyHistory } from '../../api/validators';
import { ApiError } from '../../core/errors';
import { TRADING_TEXT, tradingErrorText } from './detect';
import { has } from './paper_activity';
import { PROMOTION_MODES, sentence } from './promotion';
import { codeWords, finite, NOT_RECORDED, own, whole, words, type Row } from './risk';
import { POLICY_STATES } from './risk_limits';
import { killSwitchLabel } from './terms';

export interface PolicyHistoryView { rows: Row[]; message: string | null; heads: string[]; changes: string[][]; notes: string[] }

export const POLICY_HISTORY_NOTE = 'The Trading policy in force and the stored changes of the module and its plans. When the kill switch was changed is not stored.';
const MAX_CHANGES = 20;
const MODULE_STATES = { not_recorded: NOT_RECORDED, restricted: 'Not shown to this account', unreadable: 'Unreadable' };
const MESSAGES = { restricted: 'This account may not read module changes, so none are shown.', unreadable: 'The stored changes could not be read.' };
const KINDS = { module_enable: 'Enable the module', module_disable: 'Disable the module',
  module_configure: 'Change the module’s configuration or version', plan_lock: 'Trading plan version' };
const CONFIGURED_MODES = { data_only: 'data only', plan: 'with a Trading plan' };
const STATUS = { proposed: 'Proposed, not decided yet', approved: 'Approved', locked: 'Locked', rejected: 'Rejected', withdrawn: 'Withdrawn', superseded: 'Superseded' };
/** The kind of account, which does not show that a person acted. */
const ACTORS = { human: 'Human account', agent: 'Agent account', system: 'System', unknown: 'Not known' };

function moduleRows({ state, enabled, revision, module_version: version, updated_at: at }: Open): Row[] {
  if (state !== 'recorded') return [['Module', own(MODULE_STATES, state) ?? NOT_RECORDED]];
  return [['Module', enabled === true ? 'Enabled' : enabled === false ? 'Disabled' : NOT_RECORDED], ['Module revision', whole(revision)],
    ['Module version', words(version)], ['Module updated', words(at)]];
}
function changeRow({ at, kind, status, actor, actor_id: actorId, configured_mode: mode, experiment_id: experiment, version, digest }: Open): { plan: string; cells: string[] } {
  const sets = own(CONFIGURED_MODES, mode); const by = own(ACTORS, actor) ?? ACTORS.unknown;
  const plan = [has(experiment) && sentence(experiment), finite(version) && `version ${version}`, has(digest) && sentence(digest)].filter(Boolean).join(', ');
  return { plan, cells: [words(at), `${own(KINDS, kind) ?? codeWords(kind)}${sets ? ` (${sets})` : ''}`, own(STATUS, status) ?? codeWords(status),
    has(actorId) ? `${by} (${sentence(actorId)})` : by] };
}

/** The Policy & change history card, or null for an answer that cannot be used. `message` replaces the
 * list. The plan column is there only when a change names a plan. */
export function tradingPolicyHistory(answer: unknown): PolicyHistoryView | null {
  if (!isPolicyHistory(answer)) return null;
  const { posture, policy, kill_switch: stop, module, history } = answer;
  const { state, plan_changes: plans, total, truncated } = history; const recorded = state === 'recorded';
  const found = history.changes.slice(0, MAX_CHANGES).map(changeRow); const named = found.some(({ plan }) => plan);
  const planRows: Row[] = policy.state === 'configured' ? [['Active plan', words(policy.experiment_id)], ['Plan digest', words(policy.digest)]]
    : [['Active plan', policy.state === 'owner_only' ? 'Shown to the owner only' : own(POLICY_STATES, policy.state) ?? NOT_RECORDED]];
  // Without the plans, an empty list says nothing about them.
  const none = plans === 'included' ? 'No policy or configuration changes are recorded yet.' : 'No module changes are recorded yet.';
  return {
    rows: [['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ...planRows, ['Kill switch', killSwitchLabel(stop.state)], ...moduleRows(module)],
    message: recorded ? null : own(MESSAGES, state) ?? none,
    heads: ['When', 'Change', 'Status', 'By', ...(named ? ['Plan'] : [])],
    changes: found.map(({ cells, plan }) => (named ? [...cells, plan || 'None'] : cells)),
    notes: [
      ...(recorded && (truncated === true || (finite(total) && total > found.length)) ? [`Only the newest ${found.length} of ${String(total)} changes are shown.`] : []),
      ...(plans === 'owner_only' ? ['Changes of Trading plans are shown to the owner only.'] : []),
    ],
  };
}

/** Both codes of a disabled module say the same here, for the paper positions and for the paper orders, as on the desktop. */
export const policyHistoryErrorText = (error: unknown): string | null =>
  (error instanceof ApiError && error.status === 409 && error.code === 'module_disabled_on_server' ? TRADING_TEXT.module_disabled : tradingErrorText(error));
