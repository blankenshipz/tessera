import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';

export function ArchiveStatusScreen() {
  const { trading } = useApp();
  return (
    <Screen>
      <Text variant="muted">This read hashes the whole vendor archive on the server and can take up to two minutes. It never runs by itself.</Text>
      <Button title="Check archive now" onPress={() => trading.readArchive()} />
      <RecordView onDemand store={trading.archive} render={value => <JsonTree value={value} />} />
    </Screen>
  );
}
