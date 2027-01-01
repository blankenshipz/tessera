import { describe, expect, it } from 'vitest';
import { Root } from '../../App';
import { PROJECT, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const scout = { agent: 'scout', state: 'running', reported_at: '2030-01-01T00:00:00Z', health: { state: 'running', code: 'waiting_outcome', parked_since: '2030-01-01T00:00:00Z' }, waiting_questions: [] };
const LIST = 'GET /projects/proj1/agents'; const LEVEL = 'GET /projects/proj1/involvement';
async function open(name: 'agents' | 'agent' | 'agentLog', routes: Record<string, Reply | Handler> = {}) {
  const made = await signedIn({ routes: { 'GET /projects': { json: { projects: [PROJECT] } }, [LIST]: { json: { agents: [scout] } }, [`${LIST}/scout`]: { json: scout }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } },
    [LEVEL]: { json: { project_id: 'proj1', configured_level: 'escalation', effective_level: 'escalation', downgrades: [], scopes: [] } }, ...routes } });
  const view = await render(<Root app={made.app} />); await view.settle(() => made.app.dispatch({ type: 'push', route: name === 'agents' ? { name } : { name, agent: 'scout' } })); return view;
}
describe('agent screens', () => {
  it.each(['agents', 'agent'] as const)('shows the level, the state and the unresolved request in words (%s)', async name => {
    const view = await open(name); for (const text of ['Involvement: Escalation', 'Working', 'outcome is unknown', 'nothing to approve or repeat here']) expect(view.text()).toContain(text);
    for (const node of view.hosts('Pressable')) expect(String(node.props.accessibilityLabel)).not.toMatch(/retry|approve|repeat/i);
    if (name === 'agents') expect(view.text()).not.toContain('waiting_outcome');
  });
  it('says that a level could not be read and keeps the agent', async () => { const view = await open('agents', { [LEVEL]: { status: 503 } }); expect(view.text()).toContain('Involvement: could not be read'); expect(view.has('Open agent scout')).toBe(true); });
  it('does not show a failed read as an empty list', async () => { const view = await open('agents', { [LIST]: { status: 404 } }); expect(view.text()).not.toContain('No hosted agents in this project.'); expect(view.text()).toContain('404'); });
  it('explains a guardrail refusal in the log', async () => { const view = await open('agentLog', { [`${LIST}/scout/log`]: { json: { entries: [{ code: 'tainted_run', line: '<b>x</b>' }], next_after: 0 } } }); expect(view.text()).toContain('A guardrail refused a step'); expect(view.text()).toContain('<b>x</b>'); });
});
