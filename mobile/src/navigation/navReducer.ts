import { TABS, type ModalRoute, type Route, type TabId } from './routes';

export interface NavState { tabs: Record<TabId, Route[]>; active: TabId; modal: ModalRoute | null }
export type NavAction =
  | { type: 'push'; route: Route } | { type: 'pop' } | { type: 'replace'; route: Route }
  | { type: 'switchTab'; tab: TabId } | { type: 'openTab'; tab: TabId; route: Route }
  | { type: 'openModal'; modal: ModalRoute } | { type: 'closeModal' }
  | { type: 'projectChanged' } | { type: 'reset'; to: 'signedIn' | 'signedOut' };

export function initialNav(to: 'signedIn' | 'signedOut' = 'signedOut'): NavState {
  const tabs = Object.fromEntries(TABS.map(tab => [tab.id, [tab.root]])) as Record<TabId, Route[]>;
  if (to === 'signedOut') tabs.workspace = [{ name: 'profiles' }];
  return { tabs, active: 'workspace', modal: null };
}

export function topRoute(state: NavState): Route { const stack = state.tabs[state.active]; return stack[stack.length - 1]!; }
export function canPop(state: NavState): boolean { return state.modal !== null || state.tabs[state.active].length > 1; }

export function navReducer(state: NavState, action: NavAction): NavState {
  const stack = state.tabs[state.active];
  const withStack = (next: Route[]): NavState => ({ ...state, tabs: { ...state.tabs, [state.active]: next } });
  switch (action.type) {
    case 'push': return withStack([...stack, action.route]);
    case 'replace': return withStack([...stack.slice(0, -1), action.route]);
    case 'pop':
      if (state.modal) return { ...state, modal: null };
      return stack.length > 1 ? withStack(stack.slice(0, -1)) : state;
    case 'switchTab':
      // Tapping the open tab returns to its root.
      if (action.tab === state.active) return stack.length > 1 ? withStack(stack.slice(0, 1)) : state;
      return { ...state, active: action.tab, modal: null };
    case 'openTab': {
      const root = state.tabs[action.tab][0]!;
      return { tabs: { ...state.tabs, [action.tab]: [root, action.route] }, active: action.tab, modal: null };
    }
    case 'openModal': return { ...state, modal: action.modal };
    case 'closeModal': return state.modal ? { ...state, modal: null } : state;
    // Records open in other tabs belong to the previous project.
    case 'projectChanged': return { ...initialNav('signedIn'), tabs: { ...initialNav('signedIn').tabs, [state.active]: stack }, active: state.active };
    case 'reset': return initialNav(action.to);
  }
}
