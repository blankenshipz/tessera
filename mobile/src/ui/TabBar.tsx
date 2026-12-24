import { Pressable, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { TABS, type TabId } from '../navigation/routes';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function TabBar({ active, onSelect }: { active: TabId; onSelect: (tab: TabId) => void }) {
  const theme = useTheme(); const insets = useSafeAreaInsets();
  return (
    <View accessibilityRole="tablist" style={{ flexDirection: 'row', paddingBottom: insets.bottom, borderTopWidth: 1, borderTopColor: theme.border, backgroundColor: theme.surface }}>
      {TABS.map(tab => (
        <Pressable key={tab.id} accessibilityRole="tab" accessibilityLabel={tab.title} accessibilityState={{ selected: tab.id === active }} onPress={() => onSelect(tab.id)}
          style={{ flex: 1, minHeight: 52, alignItems: 'center', justifyContent: 'center', borderTopWidth: 3, borderTopColor: tab.id === active ? theme.accent : theme.surface }}>
          <Text variant="label" lines={1} color={tab.id === active ? theme.accent : theme.muted}>{tab.title}</Text>
        </Pressable>
      ))}
    </View>
  );
}
