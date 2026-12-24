import type { ReactNode } from 'react';
import { Platform, Text as NativeText } from 'react-native';
import { useTheme } from './theme/ThemeProvider';

type Variant = 'body' | 'muted' | 'title' | 'heading' | 'label' | 'mono' | 'error';
const STYLES = {
  body: { fontSize: 15, lineHeight: 22 }, muted: { fontSize: 13, lineHeight: 19 },
  title: { fontSize: 20, lineHeight: 26, fontWeight: '600' }, heading: { fontSize: 16, lineHeight: 22, fontWeight: '600' },
  label: { fontSize: 13, lineHeight: 18, fontWeight: '600' }, error: { fontSize: 14, lineHeight: 20 },
  mono: { fontSize: 12, lineHeight: 18, fontFamily: Platform.OS === 'ios' ? 'Menlo' : 'monospace' },
} as const;

/** Server and agent strings are shown through this component only: plain text, never markup,
 * links or HTML. */
export function Text({ children, variant = 'body', color, selectable = false, lines }: {
  children: ReactNode; variant?: Variant; color?: string; selectable?: boolean; lines?: number;
}) {
  const theme = useTheme();
  const tone = color ?? (variant === 'muted' ? theme.muted : variant === 'error' ? theme.warning : theme.text);
  return (
    <NativeText selectable={selectable} style={[STYLES[variant], { color: tone }]} {...(lines ? { numberOfLines: lines } : {})}
      {...(variant === 'title' || variant === 'heading' ? { accessibilityRole: 'header' as const } : {})}>
      {children}
    </NativeText>
  );
}
