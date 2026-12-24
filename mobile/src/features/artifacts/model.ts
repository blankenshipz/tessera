import type { Artifact, ArtifactPreview, Manifest } from '../../api/types';
import { UserError } from '../../core/errors';
import { isDigest, isIdentifier, isText } from '../../core/format';
import type { FormValues } from '../../ui/form';

const size = (value: unknown): value is number => Number.isSafeInteger(value) && (value as number) >= 0;
export function validArtifact(artifact: Artifact, projectId?: string): boolean {
  return !!artifact && isIdentifier(artifact.id) && isText(artifact.relative_path) && isDigest(artifact.sha256) && size(artifact.size) &&
    (projectId === undefined || artifact.project_id === projectId);
}
export function validManifest(manifest: Manifest | undefined, projectId: string): manifest is Manifest & { manifest_digest: string; artifacts: Artifact[] } {
  return !!manifest && manifest.project_id === projectId && manifest.status === 'quarantined' && isDigest(manifest.manifest_digest) &&
    Array.isArray(manifest.artifacts) && manifest.artifacts.every(artifact => validArtifact(artifact));
}
export function validPreview(preview: ArtifactPreview, artifactId: string): boolean {
  return preview?.artifact_id === artifactId && isText(preview.relative_path) && isDigest(preview.sha256) && size(preview.size) &&
    size(preview.preview_bytes) && preview.preview_bytes <= preview.size && typeof preview.truncated === 'boolean' &&
    typeof preview.preview_base64 === 'string' && preview.status === 'quarantined' && preview.classification === 'unclassified';
}
/** Preview bytes as text, or a fixed sentence for anything that is not valid UTF-8. */
export function previewText(preview: ArtifactPreview): string {
  let text: string;
  try {
    const bytes = Uint8Array.from(atob(preview.preview_base64 ?? ''), char => char.charCodeAt(0));
    text = new TextDecoder('utf-8', { fatal: true }).decode(bytes);
  } catch { return '(binary preview omitted)'; }
  if (!preview.truncated) { try { return JSON.stringify(JSON.parse(text), null, 2); } catch { /* not JSON */ } }
  return text;
}
export function buildDispositionBody(digest: string, revision: number, values: FormValues) {
  const rationale = (values.rationale ?? '').trim();
  if (!rationale || rationale.length > 8000) throw new UserError('Enter a bounded human review rationale.');
  return { expected_manifest_digest: digest, expected_revision: revision, disposition: 'retain_quarantined', rationale };
}
export function buildCustodyBody(values: FormValues) {
  const body = { expected_manifest_digest: (values.expected_manifest_digest ?? '').trim(), expected_revision: Number(values.expected_revision),
    action: values.action, rationale: (values.rationale ?? '').trim() };
  if (!isDigest(body.expected_manifest_digest) || !size(body.expected_revision) || !['release', 'revoke'].includes(body.action ?? '') || !body.rationale) {
    throw new UserError('Enter the exact digest, current revision, action, and rationale.');
  }
  return body;
}
