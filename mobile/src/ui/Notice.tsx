import { Pressable, View } from 'react-native';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function Notice() {
  const { workspace } = useApp(); const theme = useTheme();
  const notice = useStore(workspace.notice);
  if (!notice) return null;
  return (
    <View accessibilityLiveRegion="polite" accessibilityRole="alert" style={{ flexDirection: 'row', alignItems: 'center', gap: 12, paddingHorizontal: 12, paddingVertical: 4, borderLeftWidth: 3,
      borderLeftColor: notice.error ? theme.warning : theme.accent, backgroundColor: notice.error ? theme.warningBg : theme.selected }}>
      <View style={{ flex: 1 }}><Text variant="muted" color={theme.text}>{notice.text}</Text></View>
      <Pressable accessibilityRole="button" accessibilityLabel="Dismiss message" hitSlop={12} onPress={() => workspace.notice.set(null)}
        style={{ minHeight: 44, minWidth: 44, justifyContent: 'center', alignItems: 'center' }}>
        <Text variant="label" color={theme.accent}>Dismiss</Text>
      </Pressable>
    </View>
  );
}
