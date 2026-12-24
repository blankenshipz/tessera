import { Component, useEffect, useRef, useState, type ReactNode } from 'react';
import { Pressable, View } from 'react-native';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { Text } from './Text';
import { useTheme } from './theme/ThemeProvider';

type Scope = 'app' | 'screen';
const SENTENCES: Record<Scope, string> = {
  app: 'Tessera stopped because of an unexpected error. Try again. If it happens again, close the app and open it again.',
  screen: 'This screen stopped because of an unexpected error. Try again, or go back and open it again.',
};
const BACK_ONLINE_MS = 8000;

/** Not `Button`: the app-level boundary sits outside `AppProvider`, so nothing here may use it. */
function Failure({ scope, onRetry }: { scope: Scope; onRetry: () => void }) {
  const theme = useTheme();
  return (
    <View accessibilityRole="alert" accessibilityLiveRegion="assertive" style={{ flex: 1, justifyContent: 'center', gap: 16, padding: 24, backgroundColor: theme.canvas }}>
      <Text>{SENTENCES[scope]}</Text>
      <Pressable accessibilityRole="button" accessibilityLabel="Try again" accessibilityHint={scope === 'app' ? 'Opens Tessera again.' : 'Shows this screen again.'} onPress={onRetry}
        style={{ minHeight: 44, minWidth: 44, alignSelf: 'flex-start', justifyContent: 'center', alignItems: 'center', paddingHorizontal: 14, paddingVertical: 10,
          borderRadius: 8, borderWidth: 1, borderColor: theme.border, backgroundColor: theme.surface }}>
        <Text variant="label" color={theme.accent}>Try again</Text>
      </Pressable>
    </View>
  );
}

/** Shows a fixed sentence: an error's own text could contain server data. */
export class ErrorBoundary extends Component<{ scope: Scope; children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  override render() {
    if (!this.state.failed) return this.props.children;
    return <Failure scope={this.props.scope} onRetry={() => this.setState({ failed: false })} />;
  }
}

/** Says for a few seconds that a lost connection returned. */
export function BackOnline() {
  const app = useApp(); const theme = useTheme(); const { clock } = app.platform;
  const health = useStore(app.session.state).status?.health;
  const previous = useRef(health); const [shown, setShown] = useState(false);
  useEffect(() => {
    const returned = previous.current === 'offline' && health === 'online';
    previous.current = health;
    setShown(returned);
    if (!returned) return undefined;
    const timer = clock.setTimer(() => setShown(false), BACK_ONLINE_MS);
    return () => clock.clearTimer(timer);
  }, [clock, health]);
  if (!shown) return null;
  return (
    <View accessibilityRole="alert" accessibilityLiveRegion="polite" style={{ paddingHorizontal: 12, paddingVertical: 8, borderLeftWidth: 3, borderLeftColor: theme.accent, backgroundColor: theme.selected }}>
      <Text variant="muted" color={theme.text}>Back online.</Text>
    </View>
  );
}
