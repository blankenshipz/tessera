import type { Open } from '../../api/types';
import type { Workspace } from '../../session/workspace';
import { createRecord } from '../../sync/resource';

export const RAW_OUTPUT_BOUNDARY = 'Raw stdout/stderr is not retained by Tessera.';
type Logs = Awaited<ReturnType<Workspace['api']['campaignLogs']>>;
type Outputs = Open & { campaignId: string; outputs: Open[] };

/** Recorded run status, logs and outputs of one campaign. Reads only. */
export function createRunsController(ws: Workspace) {
  const logs = createRecord<Logs>(ws, 'campaign log');
  const outputs = createRecord<Outputs>(ws, 'campaign output list');
  return { logs: logs.state, outputs: outputs.state,
    async loadLogs(id: string, signal?: AbortSignal) {
      if (logs.state.get().value?.campaign_id !== id) logs.clear();
      await logs.load(() => ws.session.apiFor(signal).campaignLogs(id), value => value.campaign_id === id && Array.isArray(value.attempts));
    },
    async loadOutputs(id: string, signal?: AbortSignal) {
      if (outputs.state.get().value?.campaignId !== id) outputs.clear();
      await outputs.load(async () => {
        const value = await ws.session.apiFor(signal).campaignOutputs(id);
        return { ...value, campaignId: id, outputs: value.outputs as Open[] };
      }, value => Array.isArray(value.outputs));
    } };
}
