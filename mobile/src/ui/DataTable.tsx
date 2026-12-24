import { ScrollView, View } from 'react-native';
import { shown } from '../core/format';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function DataTable({ caption, headers, rows }: { caption: string; headers: string[]; rows: unknown[][] }) {
  const theme = useTheme();
  const line = (cells: unknown[], key: string, header = false) => (
    <View key={key} {...(header ? {} : { accessible: true, accessibilityLabel: cells.map((cell, index) => `${headers[index] ?? ''}: ${shown(cell)}`).join(', ') })}
      style={{ flexDirection: 'row', borderBottomWidth: 1, borderBottomColor: theme.border }}>
      {cells.map((cell, index) => (
        <View key={index} style={{ width: 132, padding: 8 }}><Text variant={header ? 'label' : 'muted'} {...(header ? {} : { color: theme.text })}>{shown(cell)}</Text></View>
      ))}
    </View>
  );
  return (
    <View style={{ gap: 6 }}>
      <Text variant="label">{caption}</Text>
      <ScrollView horizontal accessibilityLabel={caption}><View>{line(headers, 'head', true)}{rows.map((row, index) => line(row, String(index)))}</View></ScrollView>
    </View>
  );
}
