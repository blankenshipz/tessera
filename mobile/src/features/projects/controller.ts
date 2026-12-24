import type { Project } from '../../api/types';
import type { Workspace } from '../../session/workspace';
import { createPagedList } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';

export function createProjectsController(ws: Workspace) {
  const projects = createPagedList<Project>(ws, 'project', { pageSize: 100, until: 'session', check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await ws.session.apiFor(signal).projects(page)).projects });
  return { projects,
    createForm: (created: () => void): FormSpec => ({ title: 'New project', submit: 'Create project',
      fields: [{ name: 'name', label: 'Project name', kind: 'text', required: true, maxLength: 200, help: 'What are you investigating?' }],
      async onSubmit(values) {
        const body = { name: values.name };
        const { result, live } = await ws.command('project', body, key => ws.api.createProject(body, key));
        if (!live) return;
        await projects.refresh().catch(() => {});
        ws.select(result);
        created();
      } }) };
}
