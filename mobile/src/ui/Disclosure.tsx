import { useState, type ReactNode } from 'react';
import { Pressable, View } from 'react-native';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function Disclosure({ title, children, open: initial = false }: { title: string; children: ReactNode; open?: boolean }) {
  const [open, setOpen] = useState(initial); const theme = useTheme();
  return (
    <View style={{ gap: 8 }}>
      <Pressable accessibilityRole="button" accessibilityLabel={title} accessibilityState={{ expanded: open }} onPress={() => setOpen(!open)} style={{ minHeight: 44, justifyContent: 'center' }}>
        <Text variant="label" color={theme.accent}>{`${open ? '▾' : '▸'} ${title}`}</Text>
      </Pressable>
      {open ? children : null}
    </View>
  );
}
