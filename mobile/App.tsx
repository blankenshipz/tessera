import { StatusBar } from 'expo-status-bar';
import { Component, useEffect, useState, type ReactNode } from 'react';
import { SafeAreaProvider } from 'react-native-safe-area-context';
import { Text, View } from 'react-native';
import { createApp, type App as TesseraApp } from './src/app';
import { useStore } from './src/core/store';
import { Navigator } from './src/navigation/Navigator';
import { platform } from './src/platform';
import { AppProvider } from './src/ui/AppContext';
import { Loading } from './src/ui/Loading';
import { ThemeProvider } from './src/ui/theme/ThemeProvider';

/** Shows a fixed sentence: an error's own text could contain server data. */
class ErrorBoundary extends Component<{ children: ReactNode }, { failed: boolean }> {
  override state = { failed: false };
  static getDerivedStateFromError() { return { failed: true }; }
  override render() {
    if (!this.state.failed) return this.props.children;
    return <View accessibilityRole="alert" style={{ flex: 1, justifyContent: 'center', padding: 24 }}><Text>Tessera stopped because of an unexpected error. Close the app and open it again.</Text></View>;
  }
}

export function Root({ app }: { app: TesseraApp }) {
  const appearance = useStore(app.settings.appearance); const [ready, setReady] = useState(false);
  useEffect(() => {
    let stop: (() => void) | null = null; let gone = false;
    // Unreadable preferences or profiles must not keep the app from opening.
    app.start().then(off => { if (gone) off(); else stop = off; }, () => {}).finally(() => { if (!gone) setReady(true); });
    return () => { gone = true; stop?.(); };
  }, [app]);
  return (
    <SafeAreaProvider>
      <AppProvider value={app}>
        <ThemeProvider appearance={appearance}><StatusBar style="light" />{ready ? <Navigator /> : <View style={{ flex: 1, justifyContent: 'center' }}><Loading label="Opening Tessera" /></View>}</ThemeProvider>
      </AppProvider>
    </SafeAreaProvider>
  );
}

const app = createApp(platform);
export default function App() { return <ErrorBoundary><Root app={app} /></ErrorBoundary>; }
