import { files, log } from './expo-file-system';

export const shared: { uri: string; bytes: Uint8Array | undefined }[] = [];
export const control = { available: true, fail: false };
export const isAvailableAsync = async () => control.available;
export const shareAsync = async (uri: string) => {
  log.push('share');
  if (control.fail) throw new Error('share failed');
  shared.push({ uri, bytes: files.get(uri) });
};
