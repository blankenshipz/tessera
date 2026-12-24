import { useMemo } from 'react';
import { useApp } from '../ui/AppContext';
import type { ModalRoute, Route, TabId } from './routes';

/** The only navigation API screens use. */
export function useNav() {
  const { dispatch } = useApp();
  return useMemo(() => ({
    push: (route: Route) => dispatch({ type: 'push', route }),
    replace: (route: Route) => dispatch({ type: 'replace', route }),
    pop: () => dispatch({ type: 'pop' }),
    switchTab: (tab: TabId) => dispatch({ type: 'switchTab', tab }),
    openTab: (tab: TabId, route: Route) => dispatch({ type: 'openTab', tab, route }),
    openModal: (modal: ModalRoute) => dispatch({ type: 'openModal', modal }),
    closeModal: () => dispatch({ type: 'closeModal' }),
  }), [dispatch]);
}
