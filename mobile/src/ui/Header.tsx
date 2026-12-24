import { Pressable, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function Header({ title, onBack }: { title: string; onBack?: (() => void) | undefined }) {
  const app = useApp(); const theme = useTheme(); const insets = useSafeAreaInsets();
  const { status, held } = useStore(app.session.state);
  const project = useStore(app.workspace.project);
  const badge = !status ? null : held ? 'Read-only hold' : status.health === 'online' ? 'Online' : 'Offline';
  return (
    <View style={{ paddingTop: insets.top + 8, paddingBottom: 10, paddingHorizontal: 16, gap: 2, backgroundColor: theme.bar }}>
      <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 44 }}>
        {onBack ? <Pressable accessibilityRole="button" accessibilityLabel="Back" hitSlop={12} onPress={onBack}
          style={{ minHeight: 44, minWidth: 44, justifyContent: 'center' }}><Text variant="heading" color={theme.barText}>‹ Back</Text></Pressable> : null}
        <View style={{ flex: 1 }}><Text variant="heading" color={theme.barText} lines={1}>{title}</Text></View>
        {badge ? <Text variant="label" color={theme.barMuted}>{badge}</Text> : null}
      </View>
      {status ? <Text variant="muted" color={theme.barMuted} lines={1}>{`${project?.name ?? 'No project selected'} · ${status.name}`}</Text> : null}
    </View>
  );
}
