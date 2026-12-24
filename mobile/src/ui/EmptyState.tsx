import { View } from 'react-native';
import { Button } from './Button';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

export interface EmptyStateProps {
  /** What is empty. Without it, `text` stands alone as one quiet line. */
  title?: string;
  /** Why it is empty, or what to do next. */
  text?: string;
  action?: { title: string; onPress: () => unknown };
}

export function EmptyState({ title, text, action }: EmptyStateProps) {
  const theme = useTheme();
  if (!title && !action) return <Text variant="muted">{text}</Text>;
  return (
    <View style={{ gap: 8, padding: 16, borderRadius: 10, borderWidth: 1, borderStyle: 'dashed', borderColor: theme.border }}>
      {title ? <Text variant="label">{title}</Text> : null}
      {text ? <Text variant="muted">{text}</Text> : null}
      {action ? <Button title={action.title} onPress={action.onPress} /> : null}
    </View>
  );
}
