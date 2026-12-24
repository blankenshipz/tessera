import { AppState } from 'react-native';
import type { AppPhase } from './types';

export function onAppPhase(listener: (phase: AppPhase) => void): () => void {
  const subscription = AppState.addEventListener('change', state => {
    listener(state === 'active' || state === 'background' ? state : 'inactive');
  });
  return () => subscription.remove();
}
