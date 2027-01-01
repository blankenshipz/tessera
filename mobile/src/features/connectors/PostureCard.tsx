import { View } from 'react-native';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { Text } from '../../ui/Text';
import { useTheme } from '../../ui/theme/ThemeProvider';
import { POSTURE_INTRO, POSTURE_TITLE, postureView } from './posture';

/** Only reads, together with the overview above it, whose Refresh overview button covers both. */
export function PostureCard() {
  const { overview } = useApp().connectors; const theme = useTheme();
  const { status, sections } = postureView(useStore(overview.posture));
  return (
    <Card>
      <Text variant="heading">{POSTURE_TITLE}</Text>
      <Text variant="muted">{POSTURE_INTRO}</Text>
      <Text variant="muted">{status}</Text>
      {sections.map(({ title, warnings, rows, notes, connectors }) => (
        <View key={title} style={{ gap: 2 }}>
          <Text variant="label">{title}</Text>
          {warnings.map(line => <Text key={line} variant="label" color={theme.warning}>{line}</Text>)}
          {rows.map(([label, value]) => <Text key={label}>{`${label}: ${value}`}</Text>)}
          {connectors.length ? <Disclosure title="Active grants by connector">
            {connectors.map(([connector, count]) => <Text key={connector}>{`${connector}: ${count}`}</Text>)}
          </Disclosure> : null}
          {notes.map(line => <Text key={line} variant="muted">{line}</Text>)}
        </View>
      ))}
    </Card>
  );
}
