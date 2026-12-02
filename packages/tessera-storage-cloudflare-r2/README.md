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
  verify R2 bucket locks. The platform's `s3-compatible-v1` backend  owns that.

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
`data_root`), `jurisdiction` (`default`, `eu`, `fedramp`), `timeout_seconds` (1–300).

Nothing should point at a real bucket until the owner has approved the R2 account and
billing (see `design/dated-data-storage.md` §8).
