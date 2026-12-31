/** Remembers the last project opened on each connection, so that the next sign-in can start there.
 * Only a project ID is stored, under the address and identity of the connection: never a
 * credential, a name or a record. Storage is optional; without it nothing is remembered. */
const PREFIX = 'tessera.last-project.v1';
const isId = value => typeof value === 'string' && value.length > 0 && value.length <= 256;

function keyOf(connection) {
  const parts = [connection?.endpoint, connection?.organizationId, connection?.principalId];
  return isId(parts[0]) ? [PREFIX, ...parts.map(part => encodeURIComponent(part ?? ''))].join(':') : null;
}

/** `storage` is a function because a browser may refuse even to name its storage. */
export function createLastProject(storage = () => globalThis.localStorage) {
  return {
    read(connection) {
      const key = keyOf(connection);
      try { const saved = key && storage().getItem(key); return isId(saved) ? saved : null; } catch { return null; }
    },
    remember(connection, projectId) {
      const key = keyOf(connection);
      if (!key || !isId(projectId)) return;
      try { storage().setItem(key, projectId); } catch { /* Storage is optional. */ }
    },
  };
}
