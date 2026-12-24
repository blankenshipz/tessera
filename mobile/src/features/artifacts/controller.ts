import { CONFIRM_BYTES, INTEGRITY_ERROR, shareReleasedArtifact } from '../../api/artifacts';
import type { Artifact, ArtifactPreview, Manifest, Open } from '../../api/types';
import { UserError } from '../../core/errors';
import { isDigest, isIdentifier, isRevision } from '../../core/format';
import type { Platform } from '../../platform/types';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import { buildCustodyBody, buildDispositionBody, validArtifact, validManifest, validPreview } from './model';

export interface ManifestView { manifest: Manifest & { manifest_digest: string; artifacts: Artifact[] }; dispositions: Open[]; revision: number }
export interface ReleasedView { manifestId: string; artifactId: string; manifest: Manifest; preview: ArtifactPreview }
const MANIFEST_BOUND = 1000;

export function createArtifactsController(ws: Workspace, platform: Pick<Platform, 'sha256' | 'shareFile'>) {
  const { session } = ws;
  const artifacts = createPagedList<Artifact>(ws, 'project artifact', { pageSize: 100, check: item => validArtifact(item, ws.project.get()?.id),
    fetch: async (page, signal) => (await session.apiFor(signal).artifacts(requireProject(ws).id, page)).artifacts });
  const manifests = createPagedList<Manifest>(ws, 'artifact manifest', { pageSize: 100, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).artifactManifests(requireProject(ws).id, page)).artifact_manifests });
  const manifest = createRecord<ManifestView>(ws, 'quarantine manifest');
  const released = createRecord<ReleasedView>(ws, 'released quarantined artifact preview');
  const bundle = createRecord<Open>(ws, 'reproduction bundle');

  /** The exact manifest and its whole disposition history, both within a fixed bound. */
  async function openManifest(id: string, signal?: AbortSignal) {
    const project = requireProject(ws); const api = session.apiFor(signal);
    if (manifest.state.get().value?.manifest.id !== id) manifest.clear();
    await manifest.load(async () => {
      let found: Manifest | undefined;
      for (let offset = 0; offset < MANIFEST_BOUND && !found; offset += 100) {
        const page = (await api.artifactManifests(project.id, { offset, limit: 100 })).artifact_manifests;
        if (!Array.isArray(page)) throw new UserError('Manifest metadata is incomplete.');
        found = page.find(item => item.id === id);
        if (page.length < 100) break;
      }
      if (!validManifest(found, project.id)) throw new UserError('No eligible exact quarantine manifest was found in this project.');
      const exact = found; const rows: Open[] = [];
      for (let offset = 0; ; offset += 100) {
        if (offset >= MANIFEST_BOUND) throw new UserError('Disposition history exceeds the bounded review; use the operator API.');
        const page = (await api.artifactDispositions(id, { offset, limit: 100 })).dispositions;
        if (!Array.isArray(page) || !page.every(row => row.manifest_id === id && row.manifest_digest === exact.manifest_digest && isRevision(row.revision))) {
          throw new UserError('Disposition metadata is incomplete.');
        }
        rows.push(...page);
        if (page.length < 100) break;
      }
      return { manifest: exact, dispositions: rows, revision: Math.max(0, ...rows.map(row => row.revision as number)) };
    });
  }

  function dispositionForm(view: ManifestView): FormSpec {
    if (!ws.isHuman()) throw new UserError('Human artifact disposition is required.');
    const { id } = view.manifest;
    return { title: 'Human quarantine-retention review', submit: 'Record human retain-quarantined review', confirm: 'I reviewed the exact output metadata for this manifest digest.',
      details: [['Manifest', id], ['Manifest digest', view.manifest.manifest_digest], ['Disposition revision', String(view.revision)],
        ...view.manifest.artifacts.map((item): [string, string] => [item.relative_path ?? item.id, `${item.size} bytes · ${item.sha256}`])],
      effect: ['This does not release bytes, classify data, accept scientific results, publish, or disclose to an agent. Researcher retrieval requires a separate custody release.'],
      fields: [{ name: 'rationale', label: 'Human rationale', kind: 'multiline', required: true, maxLength: 8000 }],
      async onSubmit(values) {
        if (manifest.state.get().value !== view) throw new UserError('Reviewed manifest basis changed; reload exact metadata.');
        const body = buildDispositionBody(view.manifest.manifest_digest, view.revision, values);
        const { live } = await ws.command(`artifact-disposition:${id}`, body, key => ws.api.recordArtifactDisposition(id, body, key));
        if (!live) return;
        ws.say('Human retain-quarantined disposition recorded. Bytes remain quarantined; separately review custody release. No classification, scientific acceptance, publication or agent disclosure.');
        await openManifest(id).catch(() => {});
      } };
  }

  const custodyForm = (item: Manifest): FormSpec => ({ title: 'Record artifact custody release', submit: 'Record custody action',
    confirm: 'I reviewed this exact manifest digest and custody action.', details: [['Manifest', item.id]],
    effect: ['Record a separate human retain-quarantined disposition before releasing retrieval. This human action only gates private read custody. It does not classify, accept, publish, or alter evidence.'],
    fields: [{ name: 'expected_manifest_digest', label: 'Expected manifest digest', kind: 'text', required: true, digest: true, initial: item.manifest_digest ?? '' },
      { name: 'expected_revision', label: 'Current custody revision', kind: 'integer', required: true, min: 0, initial: '0' },
      { name: 'action', label: 'Action', kind: 'select', options: [{ value: 'release', label: 'Release researcher retrieval' }, { value: 'revoke', label: 'Revoke researcher retrieval' }] },
      { name: 'rationale', label: 'Rationale', kind: 'multiline', required: true, maxLength: 8000 }],
    async onSubmit(values) {
      const body = buildCustodyBody(values);
      const { live } = await ws.command(`artifact-custody:${item.id}`, body, key => ws.api.recordArtifactCustodyRelease(item.id, body, key));
      if (live) ws.say(`Artifact custody ${body.action} recorded. This does not classify, accept, publish, or alter evidence.`);
    } });

  async function openReleased(manifestInput: string, artifactInput: string) {
    const project = requireProject(ws); const manifestId = manifestInput.trim(); const artifactId = artifactInput.trim();
    if (!isIdentifier(manifestId) || !isIdentifier(artifactId)) throw new UserError('Enter an already released manifest ID and artifact ID.');
    released.clear();
    await released.load(async () => {
      const [release, preview] = await Promise.all([ws.api.releasedArtifactManifest(manifestId), ws.api.artifactPreview(manifestId, artifactId, 4096)]);
      return { manifestId, artifactId, manifest: release.manifest as Manifest, preview };
    }, view => view.manifest?.id === manifestId && view.manifest.project_id === project.id && validPreview(view.preview, artifactId));
  }

  /** Verified bytes only. Nothing is written unless the digest matches the server's header
   * and the preview that was reviewed. */
  async function download(view: ReleasedView, confirmedLarge = false): Promise<'needs-confirmation' | 'shared' | 'stale'> {
    if ((view.preview.size ?? 0) > CONFIRM_BYTES && !confirmedLarge) return 'needs-confirmation';
    const scope = ws.scope();
    const current = () => ws.current(scope) && released.state.get().value === view;
    const result = await shareReleasedArtifact({ api: { retrieveReleasedArtifact: async (manifestId, artifactId) => {
      const artifact = await ws.api.retrieveReleasedArtifact(manifestId, artifactId);
      if (artifact.sha256 !== view.preview.sha256) throw new UserError(INTEGRITY_ERROR);
      return artifact;
    } }, sink: platform, current, manifestId: view.manifestId, artifactId: view.artifactId });
    if (result.status === 'shared') ws.say(`Verified and handed to the share sheet. SHA-256 ${result.sha256.slice(0, 16)}… matches the control plane.`);
    return result.status;
  }

  const bundleForm = (view: ReleasedView): FormSpec => ({ title: 'Export reproduction bundle record', submit: 'Export bundle record', fields: [],
    details: [['Manifest', view.manifestId]], effect: ['Reproduction export is a bounded control-plane record; it may disclose missing or restricted material.'],
    async onSubmit() {
      if (released.state.get().value !== view) throw new UserError(STALE_REVIEW);
      const body = { max_bytes: 4 * 1024 * 1024 };
      const { result, live } = await ws.command(`reproduction-bundle:${view.manifestId}`, body, key => ws.api.exportReproductionBundle(view.manifestId, body, key));
      if (!live) return;
      if (!isIdentifier(result?.id) || !isDigest(result.bundle_digest) || !result.bundle) throw new UserError('The control plane did not return a bounded reproduction bundle record.');
      const { id } = result;
      ws.say(`Reproduction bundle record exported: ${id}. Review its missing or restricted material before relying on it.`);
      await bundle.load(() => ws.api.reproductionBundle(id)).catch(() => {});
    } });

  return { artifacts, manifests, manifest: manifest.state, released: released.state, bundle: bundle.state,
    openManifest, dispositionForm, custodyForm, openReleased, download, bundleForm };
}
