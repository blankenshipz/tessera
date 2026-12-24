import { View } from 'react-native';
import { isDigest, shown } from '../core/format';
import { useApp } from './AppContext';
import { Button } from './Button';
import { Text } from './Text';

/** Label/value pairs. Digests are shown in full and can be copied. */
export function RecordFields({ rows }: { rows: [string, unknown][] }) {
  const app = useApp();
  return (
    <View style={{ gap: 8 }}>
      {rows.map(([label, value], index) => (
        <View key={index} style={{ gap: 2 }}>
          <Text variant="muted">{label}</Text>
          <Text variant={isDigest(value) ? 'mono' : 'body'} selectable>{shown(value)}</Text>
          {isDigest(value) ? <Button title={`Copy ${label.toLowerCase()}`} onPress={() => app.platform.copyText(value)} /> : null}
        </View>
      ))}
    </View>
  );
}
