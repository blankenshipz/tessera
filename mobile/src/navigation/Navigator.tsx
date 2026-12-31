import { useEffect } from 'react';
import { BackHandler, KeyboardAvoidingView, Platform, View } from 'react-native';
import { useStore } from '../core/store';
import { CampaignDecisionSheet } from '../features/campaigns/CampaignDecisionSheet';
import { McpToolApprovalSheet } from '../features/connectors/McpToolApprovalSheet';
import { InboxTabBar } from '../features/inbox/InboxTabBar';
import { useApp } from '../ui/AppContext';
import { SheetHost } from '../ui/FormSheet';
import { Header } from '../ui/Header';
import { Notice } from '../ui/Notice';
import { BackOnline, ErrorBoundary } from '../ui/Recovery';
import { ShellBanners } from './ShellBanners';
import { useTheme } from '../ui/theme/ThemeProvider';
import { canPop, topRoute } from './navReducer';
import { TITLES, type ModalRoute } from './routes';
import { renderRoute } from './screens';
import { useNav } from './useNav';

function renderModal(modal: ModalRoute) {
  switch (modal.name) {
    case 'campaignDecision': return <CampaignDecisionSheet key={`${modal.campaignId}:${modal.action}`} campaignId={modal.campaignId} action={modal.action} />;
    case 'mcpToolApproval': return <McpToolApprovalSheet key={modal.approvalId} approvalId={modal.approvalId} />;
  }
}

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
      {status ? <InboxTabBar active={state.active} route={route.name} onSelect={nav.switchTab} /> : null}
      {status && state.modal ? renderModal(state.modal) : null}
      {status ? <SheetHost /> : null}
    </View>
  );
}
