import { UserError } from '../core/errors';
import { isIdentifier } from '../core/format';
import type { Api } from './endpoints';

export const CONFIRM_BYTES = 16 * 1024 * 1024;
export const INTEGRITY_ERROR = 'Released artifact retrieval integrity check failed.';

export interface ArtifactSink {
  sha256(bytes: Uint8Array): Promise<string>;
  /** Writes a cache file, opens the share sheet, and always deletes the file afterwards. */
  shareFile(name: string, content: Uint8Array, mimeType: string, stillWanted: () => boolean): Promise<boolean>;
}
export type ShareResult = { status: 'shared' | 'stale'; sha256: string };

/** Retrieve released bytes, verify their digest, and only then let them reach a file. */
export async function shareReleasedArtifact(input: {
  api: Pick<Api, 'retrieveReleasedArtifact'>; sink: ArtifactSink; current: () => boolean; manifestId: string; artifactId: string;
}): Promise<ShareResult> {
  const { api, sink, current, manifestId, artifactId } = input;
  if (!isIdentifier(manifestId) || !isIdentifier(artifactId)) throw new UserError('Select a valid released artifact.');
  if (!current()) return { status: 'stale', sha256: '' };
  const artifact = await api.retrieveReleasedArtifact(manifestId, artifactId);
  if (!current()) return { status: 'stale', sha256: '' };
  if (!artifact.sha256 || !/^[a-f0-9]{64}$/.test(artifact.sha256) || await sink.sha256(artifact.content) !== artifact.sha256) {
    throw new UserError(INTEGRITY_ERROR);
  }
  if (!current()) return { status: 'stale', sha256: '' };
  const shared = await sink.shareFile(`tessera-artifact-${artifactId}`, artifact.content, 'application/octet-stream', current);
  return { status: shared ? 'shared' : 'stale', sha256: artifact.sha256 };
}
