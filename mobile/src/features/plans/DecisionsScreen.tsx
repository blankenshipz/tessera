import { useState } from 'react';
import type { Decision } from '../../api/types';
import { shown } from '../../core/format';
import { useStore } from '../../core/store';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { Input } from '../../ui/Field';
import { JsonTree } from '../../ui/JsonTree';
import { PagedList } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { isResearchReview } from './model';

function DecisionCard({ decision }: { decision: Decision }) {
  const { plans, workspace } = useApp(); const unresolved = useStore(plans.unresolved)[decision.id];
  const [rationale, setRationale] = useState(''); const [confirmed, setConfirmed] = useState(false);
  const needsReason = isResearchReview(decision);
  const text = unresolved ? String(unresolved.body.rationale ?? '') : rationale;
  const usable = confirmed && (!needsReason || !!unresolved || !!rationale.trim());
  return (
    <Card urgent>
      <Text variant="heading">{shown(decision.kind)}</Text>
      <RecordFields rows={[['Decision', decision.id], ['Revision', decision.revision], ['Task', decision.task_id], ['Expected task revision', decision.expected_task_revision],
        ['Reviewer', decision.reviewer_principal_id], ['Expires', decision.expires_at]]} />
      <Text variant="label">Exact scope under review</Text><JsonTree value={decision.scope ?? null} />
      {unresolved ? <Text variant="error">An earlier choice has an unknown outcome. A retry repeats exactly that request.</Text> : null}
      {workspace.isHuman() ? <>
        <Input multiline label={needsReason ? 'Human rationale (required)' : 'Human rationale (optional)'} value={text} onChange={setRationale} disabled={!!unresolved} maxLength={8000} />
        <ConfirmSwitch label="I reviewed this exact decision and revision." value={confirmed} onChange={setConfirmed} />
        <Actions>
          {(['approve', 'reject'] as const).map(choice => <Button key={choice} command primary={choice === 'approve'} title={choice === 'approve' ? 'Approve' : 'Reject'}
            disabled={!usable || (!!unresolved && unresolved.body.decision !== choice)} onPress={() => plans.resolve(decision, choice, rationale)} />)}
        </Actions>
      </> : <Text variant="muted">Only a person can resolve a decision.</Text>}
    </Card>
  );
}
export function DecisionsScreen() {
  const { plans } = useApp();
  useLoad('decisions', signal => plans.decisions.refresh(signal), 'live');
  return (
    <Screen loadKey="decisions">
      <Text variant="muted">A recorded decision is intent only. It does not issue a grant or start execution. Leaving a request pending is safe; silence does not approve it.</Text>
      <PagedList list={plans.decisions} keyOf={item => `${item.id}:${item.revision}`} empty={{ title: 'No pending decisions.', text: 'Nothing is waiting for a person. New requests appear here.' }} more="More decisions" render={item => <DecisionCard decision={item} />} />
    </Screen>
  );
}
