import { useEffect } from 'react';
import { View } from 'react-native';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { useReload } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { useTheme } from '../../ui/theme/ThemeProvider';
import { HUB_INTRO, HUB_TITLE, hubView } from './hub';

/** Only reads. The surrounding screen loads it, and it reports its own failures. */
export function HubCard() {
  const { overview } = useApp().connectors; const theme = useTheme(); const reload = useReload();
  const state = useStore(overview.state); const { status, notes, label, attention, rows, expired, unlisted } = hubView(state);
  useEffect(() => () => overview.leave(), [overview]);
  return (
    <Card>
      <Text variant="heading">{HUB_TITLE}</Text>
      <Text variant="muted">{HUB_INTRO}</Text>
      <Text variant="muted">{status}</Text>
      {notes.map(line => <Text key={line} variant="muted">{line}</Text>)}
      {reload ? <Button title="Refresh overview" onPress={reload} /> : null}
      <Button title="Show everything" selected={!state.attentionOnly} onPress={() => overview.filter(false)} />
      <Button title={label} selected={state.attentionOnly} onPress={() => overview.filter(true)} />
      {attention ? <Text variant="muted">{attention}</Text> : null}
      {rows.map(row => (
        <View key={row.name} style={{ gap: 2 }}>
          <Text variant="label">{row.title}</Text>
          {row.warning ? <Text variant="label" color={theme.warning}>{row.warning}</Text> : null}
          <Text>{row.value}</Text>
          {row.details.map((line, index) => <Text key={index} variant="muted">{line}</Text>)}
        </View>
      ))}
      {expired.length ? <Text variant="label">Expired grants</Text> : null}
      {expired.map((line, index) => <Text key={index}>{line}</Text>)}
      {unlisted > 0 ? <Text variant="muted">{`${unlisted} more expired grant(s) are not listed here.`}</Text> : null}
    </Card>
  );
}
