import { shown } from '../../core/format';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function ManifestScreen({ manifestId }: { manifestId: string }) {
  const { artifacts, workspace } = useApp(); const nav = useNav();
  useLoad(`manifest:${manifestId}`, signal => artifacts.openManifest(manifestId, signal));
  return (
    <Screen loadKey={`manifest:${manifestId}`}>
      <RecordView store={artifacts.manifest} render={view => <>
        <RecordFields rows={[['Manifest', view.manifest.id], ['Manifest digest', view.manifest.manifest_digest], ['Status', view.manifest.status],
          ['Classification', view.manifest.classification], ['Late', view.manifest.late], ['Disposition revision', view.revision]]} />
        {workspace.isHuman() ? <Actions>
          <Button command title="Review quarantine retention" onPress={() => workspace.sheet.set(artifacts.dispositionForm(view))} />
          <Button command title="Review custody release" onPress={() => workspace.sheet.set(artifacts.custodyForm(view.manifest))} />
        </Actions> : <Text variant="muted">Disposition and custody are human decisions.</Text>}
        {view.manifest.artifacts.map(item => (
          <Card key={item.id}>
            <RecordFields rows={[['Path', item.relative_path], ['Artifact', item.id], ['Size', `${shown(item.size)} bytes`], ['SHA-256', item.sha256]]} />
            <Button title="Open if released" onPress={() => nav.push({ name: 'releasedArtifact', manifestId, artifactId: item.id })} />
          </Card>
        ))}
        <Text variant="title">Disposition history</Text>
        {view.dispositions.length ? view.dispositions.map((item, index) => (
          <Card key={index}><Text variant="heading">{`Revision ${shown(item.revision)}: ${shown(item.disposition)}`}</Text><Text>{shown(item.rationale)}</Text></Card>
        )) : <Text variant="muted">No disposition is recorded.</Text>}
      </>} />
    </Screen>
  );
}
