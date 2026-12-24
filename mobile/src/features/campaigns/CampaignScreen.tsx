import { cents, isText, shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { DataTable } from '../../ui/DataTable';
import { Disclosure } from '../../ui/Disclosure';
import { JsonText } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { DigestView } from './DigestView';
import { campaignActions, FINISHED, STAGE_HEADERS, stageRows } from './model';

export function CampaignScreen({ campaignId }: { campaignId: string }) {
  const { campaigns, workspace } = useApp(); const nav = useNav();
  useLoad(`campaign:${campaignId}`, signal => campaigns.open(campaignId, signal), 'live');
  return (
    <Screen loadKey={`campaign:${campaignId}`}>
      <RecordView store={campaigns.detail} render={item => {
        const label = item.spec?.metadata?.wave_label; const actions = campaignActions(item);
        return <>
          <Text variant="title">{item.spec?.name ?? campaignId}</Text>
          <RecordFields rows={[['Campaign', campaignId], ['Status', item.status], ['Stop reason', item.stop_reason], ['Revision', item.revision], ['Spec digest', item.spec_digest],
            ['Submitted by', item.submitted_by_principal_id], ['Submitted', item.created_at], ['Budget cap', cents(item.budget_cap_cents)],
            ['Held', cents(item.held_cents)], ['Settled', cents(item.settled_cents)], ['Approval', item.approval?.id], ['Approval expires', item.approval?.expires_at]]} />
          {item.pending_human_approval?.length ? <Banner title="Waiting for a person" lines={item.pending_human_approval.map(entry => [entry.kind, entry.stage_key, entry.awaiting].filter(Boolean).join(' · '))} /> : null}
          {actions.length && !workspace.isHuman() ? <Text variant="muted">Only a person can approve, reject or cancel here.</Text> : null}
          {workspace.isHuman() ? <Actions>{actions.map(action => (
            <Button key={action} command primary={action === 'approve'} title={campaigns.actionLabel(action)} onPress={() => nav.openModal({ name: 'campaignDecision', campaignId, action })} />
          ))}</Actions> : null}
          <DataTable caption="Stages" headers={STAGE_HEADERS} rows={stageRows(item)} />
          <Actions>
            <Button title="Run and attempts" onPress={() => nav.push({ name: 'campaignRun', campaignId })} />
            <Button title="Status and logs" onPress={() => nav.push({ name: 'campaignLogs', campaignId })} />
            <Button title="Outputs" onPress={() => nav.push({ name: 'campaignOutputs', campaignId })} />
            {isText(label) ? <Button title="Wave digest" onPress={() => nav.push({ name: 'waveDigest', label })} /> : null}
          </Actions>
          <Button title={FINISHED.includes(item.status ?? '') ? 'Show results digest' : 'Show results so far'} onPress={() => campaigns.showDigest(campaignId)} />
          <RecordView onDemand store={campaigns.digest} render={value => <DigestView digest={value} />} />
          <Disclosure title="Exact spec"><JsonText value={item.spec} /></Disclosure>
          {item.infra_retry_policy ? <Text variant="muted">{`Infrastructure retry policy: ${shown(item.infra_retry_policy)}`}</Text> : null}
        </>;
      }} />
    </Screen>
  );
}
