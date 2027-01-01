import { useEffect } from 'react';
import { Pressable, View } from 'react-native';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { Text } from '../../ui/Text';
import { useTheme } from '../../ui/theme/ThemeProvider';
import { GLANCE_TITLE, glanceLabel, glanceShown, type GlancePart } from './glance';

/** Only reads and opens other screens. The surrounding screen loads it, and it reports its own failures. */
export function GlanceStrip() {
  const { glance } = useApp().projects; const theme = useTheme(); const nav = useNav();
  const { status, tiles } = glanceShown(useStore(glance.state), glance.names());
  useEffect(() => () => glance.leave(), [glance]);
  const open: Partial<Record<GlancePart, () => void>> = {
    inbox: () => nav.switchTab('inbox'), agents: () => nav.switchTab('agents'), connectors: () => nav.push({ name: 'mcpConnectors' }),
  };
  return (
    <Card>
      <Text variant="heading">{GLANCE_TITLE}</Text>
      <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
        {tiles.map(tile => {
          const onPress = open[tile.name]; const label = glanceLabel(tile);
          const style = { flexGrow: 1, flexBasis: 136, minHeight: 44, gap: 2, padding: 8, borderRadius: 6, borderWidth: tile.attention ? 2 : 1, borderColor: tile.attention ? theme.warning : theme.border } as const;
          const lines = <><Text variant="muted">{tile.title}</Text><Text variant="label">{tile.value}</Text>{tile.note ? <Text variant="muted">{tile.note}</Text> : null}</>;
          return onPress ? <Pressable key={tile.name} accessibilityRole="button" accessibilityLabel={label} onPress={onPress} style={style}>{lines}</Pressable>
            : <View key={tile.name} accessible accessibilityLabel={label} style={style}>{lines}</View>;
        })}
      </View>
      <Text variant="muted">{status}</Text>
    </Card>
  );
}
