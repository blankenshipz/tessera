import { Pressable, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { TABS, type TabId } from '../navigation/routes';
import { Tag } from './Tag';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

/** `waiting` holds the count of a tab that has something waiting, such as "3 waiting". */
export function TabBar({ active, onSelect, waiting = {} }: { active: TabId; onSelect: (tab: TabId) => void; waiting?: Partial<Record<TabId, string | null>> }) {
  const theme = useTheme(); const insets = useSafeAreaInsets();
  return (
    <View accessibilityRole="tablist" style={{ flexDirection: 'row', paddingBottom: insets.bottom, borderTopWidth: 1, borderTopColor: theme.border, backgroundColor: theme.surface }}>
      {TABS.map(tab => (
        <Pressable key={tab.id} accessibilityRole="tab" accessibilityLabel={waiting[tab.id] ? `${tab.title}, ${waiting[tab.id]}` : tab.title} accessibilityState={{ selected: tab.id === active }} onPress={() => onSelect(tab.id)}
          style={{ flex: 1, minHeight: 52, alignItems: 'center', justifyContent: 'center', borderTopWidth: 3, borderTopColor: tab.id === active ? theme.accent : theme.surface }}>
          <View style={{ flexDirection: 'row', alignItems: 'center', gap: 4 }}>
            <Text variant="label" lines={1} color={tab.id === active ? theme.accent : theme.muted}>{tab.title}</Text>
            {waiting[tab.id] ? <Tag value={waiting[tab.id]!.split(' ')[0]} /> : null}
          </View>
        </Pressable>
      ))}
    </View>
  );
}
