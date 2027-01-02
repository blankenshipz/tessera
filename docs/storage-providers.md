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

### Licensed data and workers (Cloudflare R2)

By default the `cloudflare.r2` plugin keeps licensed data local. The operator can allow a bucket
declared private to hold it with `"allow_licensed_data": true` and `"bucket_access": "private"`;
data that cannot be classified still stays local. The plugin also issues *staging plans*, with which
a remote worker loads a slice of a dataset into scratch, publishes results and unloads, without any
credential. Both are described in the
[plugin's README](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-storage-cloudflare-r2/README.md#licensed-data-in-a-private-bucket)
and decided in [ADR 0357](decisions/0357-licensed-data-in-private-r2-and-worker-staging.md). The
[HistoricalData.net package](https://github.com/blankenshipz/tessera/blob/main/packages/tessera-trading-historicaldata/README.md#library-in-object-storage-slices-on-workers)
uses them to cut slices of a downloaded library. They change nothing in `platform.artifacts` or in which providers a campaign may use for licensed inputs:
for that, see `compute_tiers` in the [licence policies](platform-storage.md#licence-policies).

Download URLs of a plan live at most one hour. Upload URLs can be given up to 24 hours with
`output_expires`, so that a long job in a container that ends with it can still publish its results
([ADR 0358](decisions/0358-owner-approved-shared-compute-and-longer-upload-urls.md)).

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

### What a provider may import

A provider imports core through `tessera_control.storage_provider_kit` and the connector
seam (`connector_kit`, `dated_rows`, `licensed_labels`), and through nothing else. The
facade offers these names only:

| Names | For |
|---|---|
| `StorageProviderManifest`, `StorageUnavailable` | The manifest core requires (it accepts no other class) and the error it reports as `storage_unavailable` |
| `LocalDatedDataStorage`, `SegmentStore` | The local working copy a remote provider extends, and its segment files |
| `declared_licence_label(connector_id)` | The licence label of an installed connector. It raises `StorageUnavailable` for a connector that is unknown or cannot be loaded, so treat that as "do not place" |
| `sign`, `presign`, `signing_key`, `amz_date`, `canonical_query`, `canonical_uri`, `ALGORITHM`, `EMPTY_SHA256`, `UNSIGNED_PAYLOAD`, `UNSIGNED_SAFE`, `PRESIGN_METHODS`, `MAX_PRESIGN_SECONDS` | The AWS Signature Version 4 signer that core's S3-compatible backend also uses |
| `status_why`, `xml_body_is_safe`, `install_httpx_log_filter` | Error text limited to the HTTP status and an allowlisted S3 error code, a check that an error body is safe to parse, and a filter that strips the query string from URLs in `httpx` and `httpcore` logs |

These are core's own classes and functions, not copies. The facade opens no database, reads
no secret and registers no provider. `tests/test_plugin_public_surface.py` checks every
package under `packages/` against this list, and checks that the facade exports nothing
else; a new name is a change to this contract, made here and in that test together.
