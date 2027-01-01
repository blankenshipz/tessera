import { useEffect } from 'react';
import { View } from 'react-native';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Text } from '../../ui/Text';
import { useTheme } from '../../ui/theme/ThemeProvider';
import { READINESS_TITLE, readinessView } from './readiness';

/** Only reads and opens campaigns, and shows nothing for a project without a covered module. The surrounding screen loads it. */
export function ModuleReadinessCard() {
  const { readiness } = useApp().projects; const theme = useTheme(); const nav = useNav();
  const card = useStore(readiness.card);
  useEffect(() => () => readiness.leave(), [readiness]);
  if (!card) return null;
  const { status, rows, activity } = readinessView(card);
  const tones = { good: theme.accent, warn: theme.warning, neutral: theme.muted };
  return (
    <Card>
      <Text variant="heading">{READINESS_TITLE}</Text>
      {status ? <Text variant="muted">{status}</Text> : null}
      {rows.map(row => (
        <View key={row.id} style={{ gap: 2 }}>
          <Text variant="label">{row.name}</Text>
          <Text variant="label" color={tones[row.tone]}>{row.readiness}</Text>
          {row.details.map((line, index) => <Text key={index} variant="muted">{line}</Text>)}
          {row.campaigns.map((line, index) => <Text key={index}>{line}</Text>)}
          <Actions>
            {row.latestCampaign === null ? null : <Button title={`Open latest ${row.name} campaign`} onPress={() => nav.push({ name: 'campaign', campaignId: row.latestCampaign! })} />}
            {/* The list cannot show one module only, so the button does not promise that. */}
            <Button title="Open project campaigns" label={`Open project campaigns, from ${row.name}`} onPress={() => nav.push({ name: 'campaigns' })} />
          </Actions>
        </View>
      ))}
      {activity.length ? (
        <View style={{ gap: 2 }}>
          <Text variant="label">Recent activity</Text>
          {activity.map((line, index) => <Text key={index} variant="muted">{line}</Text>)}
        </View>
      ) : null}
    </Card>
  );
}
