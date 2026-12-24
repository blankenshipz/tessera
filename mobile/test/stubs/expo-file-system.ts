/** Files by URI. `write` settles later, as in the real module, so a missing await shows up. */
export const files = new Map<string, Uint8Array>();
export const log: string[] = [];
export const Paths = { cache: 'file:///cache' };
export class File {
  readonly uri: string;
  constructor(...parts: string[]) { this.uri = parts.join('/'); }
  get exists() { return files.has(this.uri); }
  get size() { return files.get(this.uri)?.byteLength ?? 0; }
  create() { files.set(this.uri, new Uint8Array()); log.push('create'); }
  async write(content: Uint8Array) { await new Promise(resolve => { setTimeout(resolve, 1); }); files.set(this.uri, content); log.push('write'); }
  async text() { return new TextDecoder().decode(files.get(this.uri)); }
  delete() { files.delete(this.uri); log.push('delete'); }
}
