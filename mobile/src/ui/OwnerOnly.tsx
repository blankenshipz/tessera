import type { ReactNode } from 'react';
import { useStore } from '../core/store';
import { useApp } from './AppContext';
import { EmptyState } from './EmptyState';

/** Surfaces the server refuses to other identities are not requested for them at all. */
export function OwnerOnly({ need, children }: { need: 'human' | 'local_owner'; children: ReactNode }) {
  const { status } = useStore(useApp().session.state);
  const allowed = need === 'human' ? status?.role === 'human' : status?.kind === 'local_owner';
  if (allowed) return children;
  return <EmptyState text={need === 'human' ? 'This view is available to a person only.' : 'This view needs the instance owner credential.'} />;
}
