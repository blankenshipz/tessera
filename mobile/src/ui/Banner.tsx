import type { ReactNode } from 'react';
import { View } from 'react-native';
import { Button } from './Button';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

/** With `onRetry`, offers one tap to repeat the read that failed. */
export function Banner({ title, lines = [], onRetry, children }: { title: string; lines?: string[]; onRetry?: () => unknown; children?: ReactNode }) {
  const theme = useTheme();
  return (
    <View accessibilityRole="alert" accessibilityLiveRegion="polite" style={{ gap: 8, padding: 12, borderLeftWidth: 3, borderLeftColor: theme.warning, backgroundColor: theme.warningBg }}>
      <Text variant="label" color={theme.warning}>{title}</Text>
      {lines.map((line, index) => <Text key={index} variant="muted" color={theme.text}>{line}</Text>)}
      {children}
      {onRetry ? <Button title="Try again" hint="Loads this information again." onPress={onRetry} /> : null}
    </View>
  );
}
