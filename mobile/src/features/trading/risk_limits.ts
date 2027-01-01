/** The Risk & guardrails card, aligned with desktop/trading-terms.mjs. */
import type { Open } from '../../api/types';
import { isRiskLimits } from '../../api/validators';
import { PROMOTION_MODES, sentence } from './promotion';
import { codeWords, LIMIT_STATES, LIMITS, limitText, NOT_RECORDED, own, record, words, type Row } from './risk';
import { killSwitchLabel } from './terms';

export interface RiskLimitsView { rows: Row[]; notices: { label: string; lines: string[] }[] }

export const POLICY_STATES = { ...LIMIT_STATES, not_recorded: NOT_RECORDED };
const NOTICE_GROUPS = [['block', 'Blocks'], ['warning', 'Warnings'], ['info', 'Information']] as const;
/** The server's own sentence, with what it is about when the sentence does not name it. The advice
 * about a switch that is not reported is replaced, because it names a command of the server. */
function noticeText({ code, subject, detail }: Open): string {
  if (code === 'kill_switch_not_configured') return 'The kill switch state is not reported here. It only stops simulated paper actions. Whoever runs the server can check it there.';
  const text = sentence(detail) || codeWords(code); const about = sentence(subject);
  return about && !['vendor_data', 'posture', 'kill_switch'].includes(about) ? `${text.replace(/\.$/, '')} (${about}).` : text;
}

/** The Risk & guardrails card, or null for an answer that cannot be used. A limit without a value is
 * named by its state and never becomes a number. A notice of an unknown severity is a warning. */
export function tradingRiskLimits(answer: unknown): RiskLimitsView | null {
  if (!isRiskLimits(answer)) return null;
  const { posture, guardrails, policy, notices, live_execution: live } = answer;
  const planRows: Row[] = policy.state === 'configured' ? [['Locked plan', words(policy.experiment_id)], ['Plan digest', words(policy.digest)]]
    : [['Locked plan', own(POLICY_STATES, policy.state) ?? NOT_RECORDED]];
  const severity = (item: Open) => (item.severity === 'block' || item.severity === 'info' ? item.severity : 'warning');
  const given = notices.map(record);
  return {
    rows: [
      ['Mode', own(PROMOTION_MODES, posture.state) ?? PROMOTION_MODES.not_determined], ['Execution', codeWords(posture.execution)], ['Live execution', codeWords(record(live).status)],
      ['Kill switch', killSwitchLabel(record(guardrails.kill_switch).state)],
      ...LIMITS.map(([label, name]): Row => [label, limitText(guardrails[name])]), ...planRows,
    ],
    notices: NOTICE_GROUPS.map(([name, label]) => ({ label, lines: given.filter(item => severity(item) === name).map(noticeText) })).filter(group => group.lines.length),
  };
}
