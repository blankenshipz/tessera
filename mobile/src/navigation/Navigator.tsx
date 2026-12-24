import { useEffect } from 'react';
import { BackHandler, KeyboardAvoidingView, Platform, View } from 'react-native';
import { useStore } from '../core/store';
import { CampaignDecisionSheet } from '../features/campaigns/CampaignDecisionSheet';
import { useApp } from '../ui/AppContext';
import { SheetHost } from '../ui/FormSheet';
import { Header } from '../ui/Header';
import { Notice } from '../ui/Notice';
import { BackOnline, ErrorBoundary } from '../ui/Recovery';
import { ShellBanners } from './ShellBanners';
import { TabBar } from '../ui/TabBar';
import { useTheme } from '../ui/theme/ThemeProvider';
import { canPop, topRoute } from './navReducer';
import { TITLES } from './routes';
import { renderRoute } from './screens';
import { useNav } from './useNav';

/** Only the visible screen is mounted, keyed by its route, so no screen state can outlive
 * the record it was opened for. */
export function Navigator() {
  const app = useApp(); const theme = useTheme(); const nav = useNav();
  const state = useStore(app.nav); const { status } = useStore(app.session.state);
  useEffect(() => {
    const subscription = BackHandler.addEventListener('hardwareBackPress', () => {
      if (!canPop(app.nav.get())) return false;
      app.dispatch({ type: 'pop' });
      return true;
    });
    return () => subscription.remove();
  }, [app]);
  const route = topRoute(state); const depth = state.tabs[state.active].length;
  return (
    <View style={{ flex: 1, backgroundColor: theme.canvas }}>
      <Header title={TITLES[route.name]} onBack={depth > 1 ? nav.pop : undefined} />
      {status ? <ShellBanners key={status.profileId} status={status} /> : null}
      {status ? <BackOnline key={`online:${status.profileId}`} /> : null}
      <Notice />
      <KeyboardAvoidingView behavior={Platform.OS === 'ios' ? 'padding' : 'height'} style={{ flex: 1 }}>
        <View key={`${state.active}:${depth}:${JSON.stringify(route)}`} style={{ flex: 1 }}><ErrorBoundary scope="screen">{renderRoute(route)}</ErrorBoundary></View>
      </KeyboardAvoidingView>
      {status ? <TabBar active={state.active} onSelect={nav.switchTab} /> : null}
      {status && state.modal ? <CampaignDecisionSheet key={`${state.modal.campaignId}:${state.modal.action}`} campaignId={state.modal.campaignId} action={state.modal.action} /> : null}
      {status ? <SheetHost /> : null}
    </View>
  );
}
