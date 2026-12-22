# Storage providers for research data (ADR 0199)

Research data (dated-row logs, raw vendor custody and cuts) is kept behind a narrow
storage seam, `DatedDataStorage` (`tessera_control.dated_data_store`). **Where** those
files live is chosen by a *storage provider*, a plugin discovered from the
`tessera.storage_providers` entry-point group, the same way research connectors are.

Core ships one provider, `local` (garage-local files under `data_root`), and imports no
remote storage code. Remote providers are separate distributions; the first is
`tessera-storage-cloudflare-r2` (`packages/tessera-storage-cloudflare-r2`).

## The interface

```python
class StorageProvider(Protocol):
    manifest: ClassVar[StorageProviderManifest]   # id, version, settings model, secret names,
                                                   # supports_object_lock, immutable_custody,
                                                   # capabilities (fixed vocabulary)
    @classmethod
    def open(cls, *, data_root, settings, secrets) -> DatedDataStorage: ...
    # optional: working_root(*, data_root, settings) -> Path (the local working copy)

class StorageReplication(Protocol):               # optional, on the opened storage
    def sync_connector(self, connector_id) -> dict: ...   # called after a succeeded ingest
    def publish_cut(self, cut_id) -> dict: ...            # called after a succeeded cut
```

`DatedDataStorage` itself is unchanged: `log`, `custody`, `cut_directory`, `has_log`.

## Operator config

`research-data.json` takes an optional `storage` block. Without it, nothing changes:

```json
"storage": {
  "provider": "cloudflare.r2",
  "settings": {"bucket": "tessera-dated", "prefix": "garage"},
  "secrets": {"account_id": "credential-ref:r2-account-id",
              "access_key_id": "credential-ref:r2-access-key-id",
              "secret_access_key": "credential-ref:r2-secret-access-key"}
}
```

- `settings` is validated by the provider's own strict model; secret-looking keys and
  `credential-ref:` values in settings are refused.
- `secrets` are `credential-ref:` names only, resolved from `research-data-secrets/` with the
  same 0700/0600, no-symlink rules as connector keys.
- An unknown, broken or misconfigured provider **fails closed** with the refusal code
  `storage_unavailable`; Tessera never falls back to local files silently. A replication
  failure after an ingest or cut leaves the request `succeeded` (the local working copy keeps
  the files) with `storage_sync.ok: false`; the owner copies them again with
  `tessera data resync <connector_id> [--cut <cut_id>]`.

Core also ships `platform.artifacts`: the same local working copy, with objects
placed by reference on the S3-compatible bucket profiles in `storage-backends.json` and
licensed data behind an owner-approved policy. See [platform storage](platform-storage.md).

## Reading what is configured

`GET /data/storage` (scope `data:read`, pinnable with `as_of_cursor`) and the MCP tool
`tessera_data_storage` list every discovered provider's manifest and which one is active.
They return secret **names** only: never a value, account id, endpoint or bucket. There is
no tool or route that changes storage; that is the operator's config.

## Writing a provider

Ship a distribution with an entry point whose name equals `manifest.provider_id`:

```toml
[project.entry-points."tessera.storage_providers"]
"vendor.store" = "my_package:MyProvider"
```

Keep every error fixed-text (no URL, endpoint or credential), check digests on every
read, and only claim `supports_object_lock`/`immutable_custody` if the provider enforces
them. See the R2 package for a complete example.
