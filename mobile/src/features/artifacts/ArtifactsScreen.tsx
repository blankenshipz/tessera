import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { PagedList } from '../../ui/PagedList';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';

export function ArtifactsScreen() {
  const { artifacts } = useApp(); const nav = useNav();
  useLoad('artifacts', async signal => { await Promise.all([artifacts.manifests.refresh(signal), artifacts.artifacts.refresh(signal)]); });
  return (
    <Screen loadKey="artifacts">
      <Button title="Open a released artifact by ID" onPress={() => nav.push({ name: 'releasedArtifact' })} />
      <Text variant="title">Manifests</Text>
      <PagedList list={artifacts.manifests} keyOf={item => item.id} empty={{ title: 'No artifact manifests.', text: 'Manifests appear here when a run hands over its files.' }} more="More manifests" render={item => (
        <Card label={`Open manifest ${item.id}`} onPress={() => nav.push({ name: 'manifest', manifestId: item.id })}>
          <Text variant="heading">{item.id}</Text><Tag value={item.status} />
          <Text variant="muted">{`${item.artifacts?.length ?? 0} artifact(s) · ${shown(item.classification)}`}</Text>
        </Card>
      )} />
      <Text variant="title">Project artifacts</Text>
      <PagedList list={artifacts.artifacts} keyOf={item => item.id} empty={{ title: 'No artifacts are recorded.', text: 'Files listed in this project’s manifests appear here.' }} more="More artifacts" render={item => (
        <Card><Text variant="heading">{shown(item.relative_path)}</Text><Text variant="muted">{`${item.id} · ${shown(item.size)} bytes · ${shown(item.status)} · ${shown(item.classification)}`}</Text>
          <Text variant="mono" selectable>{shown(item.sha256)}</Text></Card>
      )} />
    </Screen>
  );
}
