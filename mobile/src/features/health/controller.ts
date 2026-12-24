import type { OperatorHealth } from '../../api/types';
import { createStore } from '../../core/store';
import type { Workspace } from '../../session/workspace';
import { createRecord } from '../../sync/resource';
import { credentialBanner, type Banner } from './model';

/** The route admits only the root owner credential, so it is never called for anyone else. */
export function createHealthController(ws: Workspace) {
  const health = createRecord<OperatorHealth>(ws, 'operator health record', 'session');
  const banner = createStore<Banner | null>(null);
  ws.onClear(() => banner.set(null), 'session');

  async function load(signal?: AbortSignal): Promise<void> {
    if (!ws.isRootOwner()) return;
    const value = await health.load(() => ws.session.apiFor(signal).operatorHealth(), record => Array.isArray(record.alerts));
    if (value) banner.set(credentialBanner(value));
  }

  return { health: health.state, banner, load,
    /** Shell banner check. A health failure must not block opening a project. */
    async refreshBanner(signal?: AbortSignal): Promise<void> {
      const scope = ws.scope();
      try { await load(signal); } catch (error) {
        if (ws.sameSession(scope)) banner.set({ severity: 'warning', lines: ['Credential health could not be read. Open Operator health to retry.'] });
        throw error;
      }
    } };
}
