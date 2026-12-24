import { ActivityIndicator, View } from 'react-native';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

/** The one loading indicator. A screen reader meets it as a single busy element. */
export function Loading({ label = 'Loading' }: { label?: string }) {
  const theme = useTheme();
  return (
    <View accessible accessibilityRole="progressbar" accessibilityLabel={label} accessibilityState={{ busy: true }} accessibilityLiveRegion="polite"
      style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'center', gap: 10, minHeight: 64 }}>
      <ActivityIndicator color={theme.accent} />
      <Text variant="muted">{`${label}…`}</Text>
    </View>
  );
}
