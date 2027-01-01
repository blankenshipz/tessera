import { useEffect, useRef, useState } from 'react';
import { Pressable } from 'react-native';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

/** Runs its handler once at a time and reports failures as a notice. With `command`, it is
 * usable only while the session is online and not held read-only. */
export function Button({ title, onPress, primary = false, command = false, disabled = false, selected, hint, label }: {
  title: string; onPress: () => unknown; primary?: boolean; command?: boolean; disabled?: boolean; /** For one of several choices: whether it is the current one. */ selected?: boolean; hint?: string; /** What a screen reader says, when the title alone is ambiguous. It starts with the title. */ label?: string;
}) {
  const theme = useTheme(); const app = useApp();
  const session = useStore(app.session.state);
  const [busy, setBusy] = useState(false);
  const mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const fenced = command && !(session.status?.health === 'online' && !session.held);
  const off = disabled || busy || fenced;
  const press = async () => {
    if (off) return;
    setBusy(true);
    await app.workspace.guarded(async () => { await onPress(); });
    if (mounted.current) setBusy(false);
  };
  return (
    <Pressable accessibilityRole="button" accessibilityLabel={label ?? title} {...(hint ? { accessibilityHint: hint } : {})} accessibilityState={{ disabled: off, busy, ...(selected === undefined ? {} : { selected }) }} disabled={off} onPress={press}
      style={{ minHeight: 44, justifyContent: 'center', alignItems: 'center', paddingHorizontal: 14, paddingVertical: 10, borderRadius: 8, borderWidth: 1,
        borderColor: (primary || selected) && !off ? theme.accent : theme.border, backgroundColor: off ? theme.subtle : primary ? theme.accent : theme.surface }}>
      <Text variant="label" color={off ? theme.muted : primary ? theme.onAccent : theme.accent}>{busy ? `${title}…` : title}</Text>
    </Pressable>
  );
}
