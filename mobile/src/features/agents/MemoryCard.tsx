import { useEffect } from 'react';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { MEMORY_INTRO, MEMORY_TITLE, MEMORY_WHEN, memoryView } from './memory';
import { OverviewCard } from './OverviewCard';

/** Only reads. The surrounding screen loads it, and it reports its own failures. */
export function MemoryCard() {
  const { memory } = useApp().agents;
  const { status, rows } = memoryView(useStore(memory.state));
  useEffect(() => () => memory.leave(), [memory]);
  if (!memory.allowed()) return null;
  return <OverviewCard title={MEMORY_TITLE} intro={`${MEMORY_INTRO} ${MEMORY_WHEN}`} status={status} rows={rows} />;
}
