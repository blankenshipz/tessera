import { useState } from 'react';
import { shown } from '../../core/format';
import { useStore } from '../../core/store';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { Disclosure } from '../../ui/Disclosure';
import { Input } from '../../ui/Field';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import type { ReleasedView } from './controller';
import { previewText } from './model';

export function ReleasedArtifactScreen({ manifestId = '', artifactId = '' }: { manifestId?: string | undefined; artifactId?: string | undefined }) {
  const { artifacts, workspace } = useApp();
  const [manifest, setManifest] = useState(manifestId); const [artifact, setArtifact] = useState(artifactId);
  const [large, setLarge] = useState<ReleasedView | null>(null);
  const bundle = useStore(artifacts.bundle);
  useLoad('released', () => artifacts.openReleased(manifestId, artifactId), 'none', !!manifestId && !!artifactId);
  const download = async (view: ReleasedView, confirmed: boolean) => {
    setLarge(await artifacts.download(view, confirmed) === 'needs-confirmation' ? view : null);
  };
  return (
    <Screen>
      <Input label="Released manifest ID" value={manifest} onChange={setManifest} maxLength={128} />
      <Input label="Artifact ID" value={artifact} onChange={setArtifact} maxLength={128} />
      <Button title="Read released preview" onPress={() => artifacts.openReleased(manifest, artifact)} />
      <RecordView onDemand store={artifacts.released} render={view => <>
        <RecordFields rows={[['Path', view.preview.relative_path], ['Size', `${shown(view.preview.size)} bytes`], ['SHA-256', view.preview.sha256],
          ['Status', view.preview.status], ['Classification', view.preview.classification]]} />
        <Text variant="label">{view.preview.truncated ? `First ${shown(view.preview.preview_bytes)} bytes` : 'Complete preview'}</Text>
        <Text variant="mono" selectable>{previewText(view.preview)}</Text>
        {large === view ? <Banner title="This artifact is larger than 16 MiB" lines={['It is held in memory while its SHA-256 is checked, which may fail on an older phone.']}>
          <Button title="Download anyway" onPress={() => download(view, true)} />
        </Banner> : null}
        <Actions>
          <Button title="Download, verify and share" onPress={() => download(view, false)} />
          <Button command title="Export reproduction bundle" onPress={() => workspace.sheet.set(artifacts.bundleForm(view))} />
        </Actions>
      </>} />
      {bundle.value ? <Disclosure title="Reproduction bundle record"><JsonTree value={bundle.value} /></Disclosure> : null}
    </Screen>
  );
}
