import { Switch, View } from 'react-native';
import { HIDDEN } from './hidden';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export function ConfirmSwitch({ label, value, onChange, disabled = false }: { label: string; value: boolean; onChange: (value: boolean) => void; disabled?: boolean }) {
  const theme = useTheme();
  return (
    <View style={{ flexDirection: 'row', alignItems: 'center', gap: 12, minHeight: 44 }}>
      <Switch accessibilityRole="switch" accessibilityLabel={label} value={value} onValueChange={onChange} disabled={disabled} trackColor={{ true: theme.accent, false: theme.border }} />
      <View {...HIDDEN} style={{ flex: 1 }}><Text variant="muted" color={disabled ? theme.muted : theme.text}>{label}</Text></View>
    </View>
  );
}
