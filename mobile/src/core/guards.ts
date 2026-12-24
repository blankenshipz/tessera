/** Latest-request-wins guards (port of createReads in desktop/view-tools.mjs). A reply is
 * live only while the scope and the newest request of the same name are unchanged. */
export interface Read<S> { scope: S; live(): boolean }

export function createReads<S>({ scope, current }: { scope(): S; current(scope: S): boolean }) {
  const versions = new Map<string, number>();
  return {
    begin(name: string): Read<S> {
      const started = scope();
      const version = (versions.get(name) ?? 0) + 1;
      versions.set(name, version);
      return { scope: started, live: () => current(started) && versions.get(name) === version };
    },
    cancel(name?: string) {
      for (const [key, version] of versions) if (name === undefined || key === name) versions.set(key, version + 1);
    },
  };
}
export type Reads<S> = ReturnType<typeof createReads<S>>;

/** One command at a time per name (port of createFence without the DOM buttons). */
export function createFence(usable: () => boolean) {
  const busy = new Set<string>();
  return {
    enabled: (name: string) => !busy.has(name) && usable(),
    async run<T>(name: string, work: () => Promise<T>): Promise<T | undefined> {
      if (busy.has(name)) return undefined;
      busy.add(name);
      try { return await work(); } finally { busy.delete(name); }
    },
  };
}
