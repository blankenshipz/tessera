import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function CampaignOutputsScreen({ campaignId }: { campaignId: string }) {
  const { runs } = useApp(); const nav = useNav();
  useLoad(`outputs:${campaignId}`, signal => runs.loadOutputs(campaignId, signal));
  return (
    <Screen loadKey={`outputs:${campaignId}`}>
      <Text variant="muted">Output records only. Files can be read once a person has released their manifest.</Text>
      <RecordView store={runs.outputs} render={value => (value.outputs.length
        ? <>{value.outputs.map((item, index) => <Card key={index}><JsonTree value={item} /></Card>)}</> : <EmptyState title="No outputs are recorded." text="Outputs appear here after a stage records them." />)} />
      <Button title="Open artifacts" onPress={() => nav.push({ name: 'artifacts' })} />
    </Screen>
  );
}
