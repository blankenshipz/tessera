import { cents, shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { DigestView } from './DigestView';

export function WaveDigestScreen({ label }: { label: string }) {
  const { campaigns } = useApp(); const nav = useNav(); const key = `wave:${label}`;
  useLoad(key, signal => campaigns.showWave(label, false, signal));
  return (
    <Screen loadKey={key}>
      <RecordView store={campaigns.wave} render={wave => <>
        <RecordFields rows={[['Wave', wave.wave_label], ['Campaigns', wave.campaign_count], ['Status counts', wave.status_counts], ['Finished', wave.finished ? 'yes' : 'no'],
          ['Total cost', cents(wave.total_cost_cents)], ['Held', cents(wave.held_cents)], ['Budget cap', cents(wave.budget_cap_cents)]]} />
        {wave.campaigns?.map((item, index) => (
          <Card key={item.campaign_id ?? index}>
            <Text variant="heading">{item.name ?? shown(item.campaign_id)}</Text><Tag value={item.status} />
            <Text variant="muted">{`Arm ${shown(item.arm)} · seed ${shown(item.seed)}`}</Text>
            {item.error ? <Text variant="error">{shown(item.error)}</Text> : <Disclosure title="Digest"><DigestView digest={item} /></Disclosure>}
            {item.campaign_id ? <Button title="Open campaign" onPress={() => nav.push({ name: 'campaign', campaignId: item.campaign_id! })} /> : null}
          </Card>
        ))}
        {(wave.campaigns?.length ?? 0) < (wave.campaign_count ?? 0) ? <Button title="More campaigns" onPress={() => campaigns.showWave(label, true)} /> : null}
      </>} />
    </Screen>
  );
}
