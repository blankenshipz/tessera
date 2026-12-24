import { View } from 'react-native';
import { shown } from '../core/format';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function Tag({ value }: { value: unknown }) {
  const theme = useTheme();
  return (
    <View style={{ alignSelf: 'flex-start', paddingHorizontal: 8, paddingVertical: 2, borderRadius: 4, backgroundColor: theme.selected }}>
      <Text variant="label" color={theme.accent}>{shown(value)}</Text>
    </View>
  );
}
