# tessera-storage-cloudflare-r2

Optional Tessera storage provider: keeps research data's dated-row logs, raw custody and
cuts in a **private Cloudflare R2 bucket**, with a local working copy on the instance.
Tessera core never imports it; uninstalling it leaves the built-in `local` provider.

- Entry point: `tessera.storage_providers` → `cloudflare.r2`
- Transport: R2's S3 API (`https://<account_id>.r2.cloudflarestorage.com/<bucket>/<key>`),
  SigV4 (`region=auto`, `service=s3`), pure Python over `httpx`. No boto3.
- Raw blobs and cut files are created write-once (`If-None-Match: *`). Every read is checked
  against the sha256 recorded at write time.
- **Logs and journals grow by write-once segments.** A sync uploads only the new bytes. The first
  segment is `<file>`, later ones `<file>.segments/<offset>-<sha256>`, and the small
  `<file>.manifest.json` that lists them is the only object ever replaced, under `If-Match`. The
  remote must be a byte prefix of the local file; one that is ahead or diverged is refused. A sync
  that loses a race plans again, at most three times.
- **Upgrading from 0.1.** A single object without a manifest is read as before and becomes the first
  segment. Upgrade every writer of a bucket together: 0.1 replaces that first object, and
  0.2 then refuses to read or sync the log. 0.1 readers see only the first segment.
- A sync reads the local index, journals and log once, under the log's lock, and uploads that. Part
  of a batch that a killed ingest left in the log is rolled back first, so it is never uploaded. It
  asks for every payload the remote index already names (one HEAD each) and sends a missing one
  again.
- **A short or damaged local log is fetched again** when it is opened, if R2 has the rest. The
  bytes of a damaged one are kept as `rows.jsonl.damaged-<sha256>`. A valid local log that differs
  from the remote is never replaced. R2 is asked at most once a minute, in one attempt, and an
  outage does not stop reads of a local log.
- Malformed remote or local metadata (raw index, cut index, manifest) is an `R2StorageError`
  that says `malformed ...`.
- **Audit and delete.** `audit_replicas(connector_id=None)` lists the objects and reads their
  headers, never a body. It reports copies whose connector is licensed now, damaged objects and
  missing payloads. `delete(key, audit=report)` is the only deletion: it needs such a report of
  the same storage that names the key, and refuses an object that changed since. Local files are
  never deleted. `list(prefix)` returns `(key, size)` pairs. The token needs list and delete
  permission for these two only.
- `supports_object_lock` and `immutable_custody` are **false**: this plugin does not set or
  verify R2 bucket locks. The platform's `s3-compatible-v1` backend owns that.
- **Licensed data stays local.** A connector whose declared licence label is licensed (any
  label outside the public set, or a connector that cannot be loaded and classified) works on
  the local copy only, and no request is ever sent for it: `has_log`, `log` and `custody`
  answer from local files (`has_log` is `false` without one, so listing
  connectors keeps working beside a licensed one), and `sync_connector` and `verify_connector` return
  `{"skipped": "licensed_local_only"}`. An ingest therefore succeeds with
  `storage_sync: {"ok": true, "skipped": "licensed_local_only"}`: **there is no remote copy**.
  A cut whose manifest names such a source is skipped the same way. A cut that records no
  sources at all (no or unreadable manifest, no `sources` key, an empty list) is refused, and a
  remote cut is pulled only when every source is unlicensed. Licensed data is placed only
  through the core `platform.artifacts` provider under an owner-approved licence policy.
- **Transient failures are retried.** Transport errors and HTTP 408, 429, 500, 502, 503 and 504
  get at most 3 attempts with jittered backoff (`Retry-After` is honoured, capped at 20 s).
  Every write is conditional or content-checked, so a retry cannot overwrite other data. An
  error that outlasts the retries has `retryable: true`; other 4xx replies are never retried.
- **Listing connectors stays quick in an outage.** With no local log, `has_log` sends one HEAD
  (no retry, at most 5 s). The process remembers the answer or the failure for 60 s; a sync or
  a pulled log clears it. A log another instance has just synced can go unseen that long.
- **A failed sync does not fail the ingest.** The rows are already in the local log, so the
  request succeeds with `storage_sync: {"ok": false, "error", "retryable"}`. Copy them later
  with `tessera data resync <connector_id>` (owner only); never pay for a second ingest. A cut
  is recorded the same way: publish its local files again with
  `tessera data resync <connector_id> --cut <cut_id>`.
- Requires a `tessera-control` whose `connector_kit` has `write_durably` (the release after
  Tessera 0.153.0). The core distribution version is not bumped per release, so pip cannot enforce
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
