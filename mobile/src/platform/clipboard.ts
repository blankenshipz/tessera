import * as Clipboard from 'expo-clipboard';

/** For digests and identifiers. Nothing in the app offers to copy a credential. */
export async function copyText(text: string): Promise<void> { await Clipboard.setStringAsync(text); }
