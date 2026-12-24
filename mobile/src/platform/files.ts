import { File, Paths } from 'expo-file-system';
import * as Sharing from 'expo-sharing';
import { UserError } from '../core/errors';

function removeQuietly(file: File) {
  try { if (file.exists) file.delete(); } catch { /* the OS clears the cache directory */ }
}

/** Callers verify content first. The cache copy is deleted whether or not sharing worked. */
export async function shareFile(name: string, content: Uint8Array, mimeType: string, stillWanted: () => boolean): Promise<boolean> {
  if (!/^[A-Za-z0-9_.-]{1,200}$/.test(name)) throw new UserError('Invalid export file name.');
  if (!await Sharing.isAvailableAsync()) throw new UserError('Sharing is not available on this device.');
  const file = new File(Paths.cache, name);
  try {
    file.create({ overwrite: true });
    await file.write(content);
    if (!stillWanted()) return false;
    await Sharing.shareAsync(file.uri, { mimeType });
    return true;
  } finally { removeQuietly(file); }
}

/** Reads a picked file after checking its size, then deletes the picker's cache copy. */
export async function readPickedText(uri: string, maxBytes: number): Promise<string> {
  const file = new File(uri);
  try {
    if (file.size > maxBytes) throw new UserError('That file is too large to be a control-plane credential.');
    return await file.text();
  } finally { removeQuietly(file); }
}
