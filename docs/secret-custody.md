# Secret custody

How Tessera keeps the static tokens of MCP connections, and other enrolled secrets, on the host that
uses them. Each secret version is sealed with its own data key. The key that protects the data keys
(the key-encryption key, KEK) lives somewhere else.

This page covers the custody library, its owner command line and the credential lease backend.

**What is not connected yet.** No broker service in this repository opens sealed connection tokens, and
no control API route uses the production lease backend: the worker access route still uses the test
backend, which a production state directory refuses. The macOS enrollment dialog is described in
[Protected secret enrollment](protected-secret-enrollment.md); on Linux that helper still refuses.
Installing a model API key for a service is a separate procedure:
[Service credentials](service-credentials.md).

## Architecture

| Part | Holds | Never holds |
|---|---|---|
| Control plane (API and database) | Metadata: references, versions, state, expiry | Plaintext, data keys, KEKs or sealed blobs in the database |
| Custody (the broker's side) | Sealed blobs in `mcp-secrets/`; loads a KEK only while it uses it | Plaintext on disk |
| KEK source | The KEK: Keychain, systemd credential or root-owned file | Sealed blobs |

The design separates processes: the broker opens secrets, and the control plane sees metadata only.
Separation is a deployment property. The code cannot protect a KEK from another process that runs as
the same user and can reach the same KEK source.

No plaintext goes into the database, so none reaches a backup of it. `tessera backup` copies the
database and project objects; it does not copy `mcp-secrets/` or `mcp-secret-custody.json`. After a
restore on another host, enroll the tokens again. A filesystem snapshot can still contain sealed blobs,
so keep KEKs out of the same snapshot.

### Envelope encryption

- Every secret version gets a fresh random 256-bit data encryption key (DEK).
- The DEK encrypts the secret with AES-256-GCM. The KEK then encrypts (wraps) the DEK with AES-256-GCM.
  Each encryption uses a fresh nonce.
- Both layers authenticate the same binding as additional data (AAD):
  `(org_id, connection_id, owner_principal_id or "service", secret_version)`. The wrapped DEK is also
  bound to its KEK id.
- The caller states the binding it expects. A blob copied to another organization, connection, owner or
  version does not open.

Blobs are private files: directory mode 0700, file mode 0600, owned by the user that reads them, no
symlinks. Writes are atomic, and an existing version is never overwritten.

Envelope encryption needs the `cryptography` package, which the `salad` extra installs. Without it,
sealing and opening are refused with `crypto_unavailable`.

## Where the KEK lives

| Platform | KEK custody | Status |
|---|---|---|
| macOS | Keychain, through the native binding in `os_secret_store` (never the `security` tool) | Available |
| Linux, systemd | A file in `$CREDENTIALS_DIRECTORY`, preferably from `LoadCredentialEncrypted=` (TPM or host key) | Available when configured |
| Linux, operator file | A root-owned 0600 file you name, read through `compute_vendor_secrets.resolve_credential` | Available when configured, for a root process only |
| Linux, no KEK configured | None | Reports `unavailable`; nothing is stored |
| Windows | None | Unavailable (`custody_unavailable`) |
| Memory and fake backends | Process memory | Tests only; refused with `non_production_backend_refused` for a production state directory |

Every state directory counts as production unless test mode is explicit. A directory that contains
`mcp-secret-custody.json` is production even in test mode.

An environment variable is never a KEK source (`kek_source_env_refused`): variables leak into child
processes, crash reports and `/proc`.

### Configure a KEK

A KEK is 32 random bytes, written as 64 hex characters or as base64. Name the sources in
`mcp-secret-custody.json` in the state directory. The file must be private (mode 0600) and owned by
root or the user that runs the process. It holds locations, not keys:

```json
{
  "active_kek": "kek-2",
  "keks": {
    "kek-2": {"source": "systemd", "name": "tessera-mcp-kek"},
    "kek-1": {"source": "file", "path": "/etc/tessera/mcp-kek-1"}
  }
}
```

New secrets use `active_kek`. The other entries only open older blobs. For macOS, use
`{"source": "keychain"}` and generate the key inside the Keychain with
`python -m tessera_control.mcp_secret_cli create-keychain-kek --kek-id kek-1`.

### Linux with systemd

Create an encrypted credential as root:

```sh
openssl rand -hex 32 | systemd-creds encrypt --name=tessera-mcp-kek - /etc/tessera/tessera-mcp-kek.cred
```

Load it in the unit that needs it:

```ini
[Service]
LoadCredentialEncrypted=tessera-mcp-kek:/etc/tessera/tessera-mcp-kek.cred
```

The path to the credential may contain no symlink. The directory must be owned by root or the service
user and not writable by others. The credential must be a regular file with the same owner rule and
**no group or other permission bits**.

With `User=`, some systemd versions grant access through an ACL. The file then shows mode 0440 and is
refused with `kek_unavailable`. Check the mode inside the unit before you rely on this source.

`$CREDENTIALS_DIRECTORY` exists only inside the unit. Commands that need the KEK (`enroll`, `verify` and
`rotate-kek`) must run where the credential is loaded, or take `--credentials-dir`.

### Linux with an operator file

The file must be root-owned, mode 0600, with no symlink in its path. The reading process must also be
root, so a service that runs as another user needs the systemd source.

## Owner command line

Run `python -m tessera_control.mcp_secret_cli` on the broker's host, as the broker's user. The token
comes from `--stdin` or `--secret-file`, never from an argument, so it is not in the process list or the
shell history.

```sh
python -m tessera_control.mcp_secret_cli enroll --state-dir /var/lib/tessera \
  --org-id org_example --connection-id conn_example --secret-version 1 \
  --secret-file /root/connection-token
```

| Command | What it does | Needs a KEK |
|---|---|---|
| `enroll` | Seals a token as a new version | Yes |
| `inspect` | Shows one version's metadata | No |
| `verify` | Checks that one version opens; does not show it | Yes |
| `list` | Shows every version's metadata, and unreadable blobs with an error code | No |
| `rotate-kek` | Re-wraps every blob with the active KEK | Yes, old and new |
| `purge-orphans` | Removes versions older than `--secret-version` | No |
| `destroy` | Removes one version | No |
| `create-keychain-kek` | Generates a KEK in the macOS Keychain | No |

- A token is one line of 16 to 16384 bytes of UTF-8 text. One trailing newline is removed.
- A secret file must be an absolute path to a private regular file owned by root or the current user.
  The command does not delete it; remove it yourself after `verify` succeeds.
- `--owner-principal-id` names the person who owns the connection. The default is `service`.
- `--kek` with `--active-kek` replaces the configured keyring for one command.
- Output is JSON metadata only. A refusal prints `error` and `detail` to standard error and exits 2.
- The command writes no database record. A sealed blob alone grants no connection or tool.
- The owner can [record a connection](mcp-connector-hub.md#register-a-connection-without-a-sign-in) that
  names a sealed token by version, KEK and digest. The broker does not open sealed tokens yet, so that
  connection cannot be used.

## Rotate the KEK

1. Add the new KEK to `mcp-secret-custody.json`, make it `active_kek`, and keep the old entry.
2. Run `python -m tessera_control.mcp_secret_cli rotate-kek --state-dir /var/lib/tessera`.
3. Read the report: `rewrapped`, `already_current` and `failed`. If any blob failed, the command exits 1
   and `failed` gives a code for each file. Fix the cause and run it again; repeating is safe.
4. Remove the old KEK only when `failed` is empty.

Rotation unwraps each DEK in memory and wraps it under the new KEK. It does not decrypt the secret and
writes no plaintext to disk. Each blob is checked, replaced atomically and read back. A blob that fails
before replacement stays as it was.

Rotating the KEK does not change the token. If a token leaked, replace it at its provider, enroll the
new one as the next version and destroy the old one.

## Remove versions

- `purge-orphans` keeps the version you name and removes the older ones. It removes nothing if that
  version is missing or unsafe. Newer versions stay, because a refresh may be about to make one current;
  add `--include-newer` only when no refresh is in progress.
- `destroy` removes one version. It needs no KEK, so it works after a KEK is lost.

Both unlink files. They do not erase copies in filesystem snapshots, which stay openable while the KEK
that wrapped them exists. To end that access, rotate to a new KEK and then destroy the old one.

## Credential lease backend

`production_secret_backend(state_dir)` in `credential_leases` returns a `CustodySecretBackend` over the
host's real store. On a host without custody it refuses; it never falls back to a fake.
`_FakeSecretBackend` is for tests only.

- A lease must name `credential-ref:<32 hex>:<version>`. That version must be the active, unexpired
  enrollment of the lease's own organization and project.
- A handle is short-lived. Each use checks the lease and the enrollment again, so revoking either one
  stops handles that were already issued.
- The backend keeps only digests of handles in memory. It returns a secret in a buffer that the caller
  wipes.

## Limits and non-goals

- No custody on Windows.
- No KEK from an environment variable.
- No plaintext in the database or its backups.
- No enrollment of static tokens through the web proxy. Use the owner command line on the host.
- No protection from root, or from a process that can read both the KEK and the blobs.
- Python cannot guarantee memory erasure. Tessera wipes the buffers it owns; copies made by libraries
  may remain.
- A lost KEK cannot be recovered. Enroll the affected tokens again.
