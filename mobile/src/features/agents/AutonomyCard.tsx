import { useEffect } from 'react';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { AUTONOMY_INTRO, AUTONOMY_TITLE, autonomyView } from './autonomy';
import { OverviewCard } from './OverviewCard';

/** Only reads. The surrounding screen loads it, and it reports its own failures. */
export function AutonomyCard() {
  const { autonomy } = useApp().agents;
  const { status, rows } = autonomyView(useStore(autonomy.state));
  useEffect(() => () => autonomy.leave(), [autonomy]);
  if (!autonomy.allowed()) return null;
  return <OverviewCard title={AUTONOMY_TITLE} intro={AUTONOMY_INTRO} status={status} rows={rows} />;
}
