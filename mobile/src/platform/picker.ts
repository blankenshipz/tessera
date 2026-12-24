import * as DocumentPicker from 'expo-document-picker';
import { UserError } from '../core/errors';
import { readPickedText } from './files';

export async function pickTextFile(maxBytes: number): Promise<string | null> {
  const result = await DocumentPicker.getDocumentAsync({ type: '*/*', copyToCacheDirectory: true, multiple: false });
  const asset = result.canceled ? undefined : result.assets[0];
  if (!asset) return null;
  try { return await readPickedText(asset.uri, maxBytes); } catch (error) {
    throw error instanceof UserError ? error : new UserError('That file could not be read.');
  }
}
