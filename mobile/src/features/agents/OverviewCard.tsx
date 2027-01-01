import { View } from 'react-native';
import { Card } from '../../ui/Card';
import { Text } from '../../ui/Text';
import { useTheme } from '../../ui/theme/ThemeProvider';

export interface OverviewRow { name: string; title: string; value: string; details: string[]; warning: string | null }

/** A read-only card at the top of the agents screen: fixed words, a status line and one row for each part. */
export function OverviewCard({ title, intro, status, rows }: { title: string; intro: string; status: string; rows: OverviewRow[] }) {
  const theme = useTheme();
  return (
    <Card>
      <Text variant="heading">{title}</Text>
      <Text variant="muted">{intro}</Text>
      <Text variant="muted">{status}</Text>
      {rows.map(row => (
        <View key={row.name} style={{ gap: 2 }}>
          <Text variant="label">{row.title}</Text>
          {row.warning ? <Text variant="label" color={theme.warning}>{row.warning}</Text> : null}
          <Text>{row.value}</Text>
          {row.details.map((line, index) => <Text key={index} variant="muted">{line}</Text>)}
        </View>
      ))}
    </Card>
  );
}
