import type { ReactNode } from 'react';
import { Pressable, View } from 'react-native';
import { useTheme } from './theme/ThemeProvider';

export function Card({ children, onPress, label, urgent = false }: { children: ReactNode; onPress?: () => void; label?: string; urgent?: boolean }) {
  const theme = useTheme();
  const style = { gap: 6, padding: 14, borderRadius: 10, borderWidth: urgent ? 2 : 1, borderColor: urgent ? theme.warning : theme.border, backgroundColor: theme.surface };
  if (!onPress) return <View style={style}>{children}</View>;
  return <Pressable accessibilityRole="button" {...(label ? { accessibilityLabel: label } : {})} onPress={onPress} style={style}>{children}</Pressable>;
}
