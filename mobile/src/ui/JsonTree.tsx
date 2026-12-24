import { View } from 'react-native';
import { pretty, shown } from '../core/format';
import { Disclosure } from './Disclosure';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

const LIMIT = 100;
/** Exact JSON, as selectable text. */
export function JsonText({ value }: { value: unknown }) {
  const theme = useTheme();
  return <View style={{ padding: 10, borderRadius: 6, backgroundColor: theme.subtle }}><Text variant="mono" selectable>{pretty(value)}</Text></View>;
}
/** Collapsible view of a response whose extra fields are open-ended. */
export function JsonTree({ value, depth = 0 }: { value: unknown; depth?: number }) {
  if (typeof value !== 'object' || value === null) return <Text selectable>{shown(value)}</Text>;
  const entries = Object.entries(value);
  if (!entries.length) return <Text variant="muted">empty</Text>;
  if (depth >= 6) return <JsonText value={value} />;
  return (
    <View style={{ gap: 6, paddingLeft: depth ? 12 : 0 }}>
      {entries.slice(0, LIMIT).map(([key, item]) => (typeof item === 'object' && item !== null ? (
        <Disclosure key={key} title={`${key} (${Object.keys(item).length})`}><JsonTree value={item} depth={depth + 1} /></Disclosure>
      ) : (
        <View key={key}><Text variant="muted">{key}</Text><Text selectable>{shown(item)}</Text></View>
      )))}
      {entries.length > LIMIT ? <Text variant="muted">{`${entries.length - LIMIT} more entries are not shown.`}</Text> : null}
    </View>
  );
}
