# tessera-storage-cloudflare-r2

Optional Tessera storage provider: keeps research data's dated-row logs, raw custody and
cuts in a **private Cloudflare R2 bucket**, with a local working copy on the instance.
Tessera core never imports it; uninstalling it leaves the built-in `local` provider.

- Entry point: `tessera.storage_providers` → `cloudflare.r2`
- Transport: R2's S3 API (`https://<account_id>.r2.cloudflarestorage.com/<bucket>/<key>`),
  SigV4 (`region=auto`, `service=s3`), pure Python over `httpx`. No boto3.
- Raw blobs and cut files are created write-once (`If-None-Match: *`); logs and journals are
  pushed append-only (the remote must be a byte prefix of the local file, replaced with
  `If-Match`). Every read is checked against the sha256 recorded at write time.
- `supports_object_lock` and `immutable_custody` are **false**: this plugin does not set or
  verify R2 bucket locks. The platform's `s3-compatible-v1` backend owns that.
- **Licensed data is refused.** A connector whose declared licence label is licensed (any
  label outside the public set, or a connector that cannot be loaded and classified) is
  never synced, and its log or custody is never pulled through this plugin; a cut whose
  manifest names such a source, or records no sources at all (no manifest, no `sources`
  key, an empty list), is never published or pulled. The refusal happens before any request,
  including the remote HEAD of `has_log` and the remote GET of `verify_connector`. Licensed data is placed only through the core `platform.artifacts` provider under
  an owner-approved licence policy.
- Requires a `tessera-control` that ships `tessera_control.s3_errors` (Tessera 0.151.1 or
  later). The core distribution version is not bumped per release, so pip cannot enforce
  this; on an older core the plugin fails to import and `deploy-check` reports it as
  installed but not loadable.
- Errors carry the operation, the opaque key and the HTTP status with an allowlisted S3 error
  code (for example `HTTP 403 (SignatureDoesNotMatch)`), never the provider's message,
  endpoint, account id or credentials.

## Operator config (`<state>/research-data.json`, mode 0600)

```json
{
  "data_root": "/srv/tessera-data",
  "storage": {
    "provider": "cloudflare.r2",
    "settings": {"bucket": "tessera-dated", "prefix": "garage"},
    "secrets": {
      "account_id": "credential-ref:r2-account-id",
      "access_key_id": "credential-ref:r2-access-key-id",
      "secret_access_key": "credential-ref:r2-secret-access-key"
    }
  }
}
```

Each ref is a file in `<state>/research-data-secrets/` (directory 0700, file 0600). Inline
secrets are refused. Settings: `bucket` (required), `prefix`, `cache_dir` (absolute; default
`data_root`), `jurisdiction` (`default`, `eu`, `fedramp`, `us`), `timeout_seconds` (1–300).

`R2Client(..., endpoint_override="http://127.0.0.1:<port>")` and the module seam
`ENDPOINT_OVERRIDE` exist for tests against a local loopback stand-in only (loopback http is
the only value accepted); they are not settings and `research-data.json` cannot reach them.

Stage outputs (`artifact_large`) placed on a Cloudflare R2 bucket do **not** use this plugin:
they go through the core `s3-compatible-v1` backend with a `cloudflare-r2` bucket profile, so
they work with this package absent.

Nothing should point at a real bucket until the owner has approved the R2 account and
billing (see `design/dated-data-storage.md` §8).
