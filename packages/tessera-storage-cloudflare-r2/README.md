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
  missing payloads. Apart from a staging session's own uploads, `delete(key, audit=report)` is the only deletion: it needs such a report of
  the same storage that names the key, and refuses an object that changed since. Local files are
  never deleted. `list(prefix)` returns `(key, size)` pairs. The token needs list and delete
  permission for these two and for clearing a staging session's uploads.
- `supports_object_lock` and `immutable_custody` are **false**: this plugin does not set or
  verify R2 bucket locks. The platform's `s3-compatible-v1` backend owns that.
- **Licensed data stays local by default** ([opt in](#licensed-data-in-a-private-bucket)). A connector whose declared licence label is licensed (any
  label outside the public set, or a connector that cannot be loaded and classified) works on
  the local copy only, and no request is ever sent for it: `has_log`, `log` and `custody`
  answer from local files (`has_log` is `false` without one, so listing
  connectors keeps working beside a licensed one), and `sync_connector` and `verify_connector` return
  `{"skipped": "licensed_local_only"}`. An ingest therefore succeeds with
  `storage_sync: {"ok": true, "skipped": "licensed_local_only"}`: **there is no remote copy**.
  A cut whose manifest names such a source is skipped the same way. A cut that records no
  sources at all (no or unreadable manifest, no `sources` key, an empty list) is refused, and a
  remote cut is pulled only when every source is unlicensed.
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
`data_root`), `jurisdiction` (`default`, `eu`, `fedramp`, `us`), `timeout_seconds` (1–300),
`allow_licensed_data` (default `false`) and `bucket_access` (only `"private"`).

## Licensed data in a private bucket

```json
"settings": {"bucket": "tessera-dated", "prefix": "garage",
             "allow_licensed_data": true, "bucket_access": "private"}
```

With both settings, data under a **known** licence label is synced, published, read through,
verified and pulled like any other. Check first that the vendor's terms allow it.

- `bucket_access: "private"` is your declaration that the bucket has **no `r2.dev` address and no
  custom domain**. The S3 API cannot show either, so Tessera cannot check it: look in the
  Cloudflare dashboard. `allow_licensed_data` without it is refused, and no setting accepts a
  public address.
- Before licensed data moves, the plugin sends one listing without a signature. Unless the bucket
  refuses it (HTTP 400, 401 or 403), nothing is sent. A pass is remembered for 10 minutes.
- **What cannot be classified stays local**, opt-in or not: a connector that is unknown or does not
  load, and a cut that names one, are skipped as above. A cut that records no sources is refused.
  The opt-in covers licences you know; such data names none. Trading connectors load only while the
  Trading module is enabled.
- Every object written for licensed data has the metadata `tessera-licensed-storage:
  operator-opt-in` and `tessera-licence-labels`. Keys never name a licence. `audit_replicas` shows
  both (`licensed_basis`, `licence_labels`), and `licensed_without_opt_in` lists licensed copies
  that lack them, for example of a connector relabelled after its data was stored.
- Turning the setting off stops new copies and reads. It deletes nothing: use the audit.
- `tessera storage replica-audit` does not know the opt-in. It reports these copies as
  `licensed_replica`, filesets and staging records as `unknown_key`, and exits 1.

## Load and unload on a worker

A remote worker can load only the slice it needs, work on it, publish results and remove it all.
It gets a *staging plan*: a file of short-lived presigned URLs with the size and sha256 of each
object. It never gets an R2 secret, a vendor key or a control credential.

**1. Issue a plan** (control side, in Python; there is no HTTP route or `tessera` command for it):

```python
from pathlib import Path
from tessera_control.research_data_config import load_data_config
from tessera_control.storage_providers import resolve_storage

state = Path("/srv/tessera-state")
storage = resolve_storage(state, load_data_config(state))
plan = storage.staging_plan(
    cut_id=cut_id,
    issued_for="worker 12, provider X",
    issued_by="the operator",
    max_outputs=8,
    max_output_bytes=10**9,
    expires=3600,
    output_expires=6 * 3600,  # optional: for a job longer than the downloads live
)
plan.write("plan.json")  # mode 0600
```

Name one dataset: `cut_id` (a published cut), `connector_id` (a synced log and custody) or
`fileset_id` (a library, or the results of another session). `only=[...]` selects files by path, or
a directory ending in `/`. Without `max_outputs` the plan has no upload URLs. `expires` is 60 to
3600 seconds (default 900). `output_expires` gives the upload URLs a longer life, from `expires` up to
86400 seconds (24 hours); without it they end with the downloads. It needs `max_outputs`.

`issued_for` is required: one line of at most 200 characters that names the worker and its provider,
or says who holds the copy. `issued_by` is optional. Both are stored with the files and the time in
the session's `session.json` in the bucket, before any URL exists; the plan does not contain them. Text
that looks like a URL or a key is refused, but that check is no guarantee: put no secret there.

> **A plan is a bearer token until it expires.** Whoever has the file can read that slice. Send it
> over a private channel and do not log it. Its URLs contain the endpoint (with the account id), the
> bucket name and the access key id, but never the secret.

> **Issuing a plan is the operator's decision.** It is checked against the opt-in, not against core's
> compute admission or sealed windows, neither of which sees a plan. Issue one only for a provider
> and a period you may use for this data. A campaign on the same provider needs a licence policy that
> names its tier instead.

**2. Run on the worker:**

```sh
python -m tessera_storage_cloudflare_r2.staging run --plan plan.json \
  --scratch-root /scratch --budget-bytes 20000000000 -- python job.py
```

The job reads `$TESSERA_STAGE_DATA` and writes to `$TESSERA_STAGE_OUT`. Results are uploaded only if
the job exits 0. `staging.py` needs only the Python standard library, so a worker without this package
can run a copy of the file.

> **A job must end before its upload URLs do.** By default they end with the downloads, at most one hour
> after the plan was issued. For a longer job set `output_expires` above its longest run time, the load
> and the upload included. This matters most in a container that is removed when its command ends:
> nobody can send it renewed URLs, and results kept in `out/` are lost with it. On a worker that stays,
> `run` keeps the results, and you publish them with renewed URLs, as below.

A plan with longer uploads has the extra key `outputs.expires_at`. `staging.py` reads it from
0.3.1 on; a copy from 0.3.0 refuses the plan (`plan_invalid`), so update the copy on the worker first.
Plans without the key work with both.

What `run` leaves on the worker:

| Outcome | Scratch |
|---|---|
| success | all removed |
| the job fails, or SIGTERM arrives while it runs | all removed, **including what the job wrote**: partial results are not kept |
| the job exits 0 but publishing fails (expired URLs, a failed or interrupted upload, too many or too large results) | the inputs are removed and **`out/` is kept**; exit 2 (143 after SIGTERM), and the report has the `session`, `"evicted": false`, the `error` and the path `out` |
| SIGKILL, a crash | everything stays until a sweep |

To publish kept results, call `storage.renew_outputs(session)` on the control side (it takes `expires`
and `output_expires` too), send the new plan,
and on the worker run `publish --plan renewed.json --scratch-root /scratch`, then
`unload --session ID`. To drop them, only `unload`. **Kept results are not kept forever**: the next
load more than 24 hours after the failed publish sweeps them.

The job runs in its own process group. When it ends or is stopped, processes it left in that group are
killed.

| Command | Does |
|---|---|
| `run` | load, run, publish (`--no-publish` to skip, which drops the results), unload |
| `load`, `publish`, `unload --session ID` | the same steps one by one; **you** must run `unload` |
| `sweep --older-than-hours N` | removes sessions older than N hours (default 24) that no running process holds |

**Every `load` and `run` first sweeps the scratch root with the 24-hour default.** A session you loaded
with the separate `load` command is held by no process, so a later load removes it, results included,
once it is 24 hours old. Publish and unload it before that.

In Python, `with staged(load_plan(path), scratch_root, budget_bytes=n) as session:` loads and always
removes everything, results too. Call `session.publish()` inside the block and handle its
`StagingError` there, for example by publishing with a renewed plan.

- A load is refused before any download when the slice, `--work-bytes` and the other sessions under the
  scratch root exceed `--budget-bytes` (`scratch_budget_exceeded`), or when less than
  `--reserve-bytes` (256 MiB) of the disk would stay free (`scratch_disk_full`).
- **`--work-bytes` is what the job itself will write**, temporary files and results (default 0, which
  counts only the slice). It is claimed for as long as the session exists, so that later loads leave
  room for it. Nothing stops a job that writes more.
- Loads under one scratch root check and claim one at a time, with the lock file
  `.tessera-stage.lock`. It is empty and stays there.
- Every object must match its sha256 and size; otherwise the whole load is removed
  (`digest_mismatch`).
- A download that starts after the plan expired fails, also while its upload URLs still live. A renewed plan has upload URLs only.

**3. Accept the results** (control side): `storage.accept_outputs(session)` reads every upload back,
compares it with the worker's manifest and stores all of it as a fileset with the session's id, or
refuses all of it. Results carry the licence labels of their inputs. They are not added to a
connector's log or to the control database.

Refused uploads (`OutputsRefused`) are deleted at once, only under the session's own `out/`; outputs that
had already passed in that attempt keep their copy under `files/<session>/`, which the audit lists.
Results the worker has not finished publishing, an outage and a full disk are not refusals and delete
nothing.

> **Upload URLs do not limit size, so they can cost money.** R2 accepts whatever the holder of a plan
> sends, up to its own limit for each object. `max_output_bytes` binds the worker command and is checked
> again when you accept, not by the bucket. Until then you pay for storing it. Keep `max_outputs` and
> `output_expires` as small as the job allows: until the URLs end, their holder can upload again, also
> after you accepted or discarded the results. Only replacing the R2 access key ends them earlier.

Nothing clears abandoned sessions by itself. List what is waiting, and drop what you do not want after
its upload URLs have expired (until then their holder can upload again). With `output_expires`, the
session's `session.json` has the time as `outputs_expire_at`; a renewal is not recorded there:

```python
top = storage.key("staging") + "/"
paths = [key.removeprefix(top).split("/") for key, size in storage.list_objects(top)]
waiting = {path[0] for path in paths if path[1] == "out"}
storage.discard_outputs(session)  # one of them; returns how many uploads were deleted
```

**Libraries.** `storage.publish_library(connector_id, root, files)` stores a directory of files once by
content, streamed, at most 5 GiB each. Unchanged files are not sent again for the next version.
Here data that must stay local is an error, not a skip. Nothing local is deleted.

`R2Client(..., endpoint_override="http://127.0.0.1:<port>")` and the module seam
`ENDPOINT_OVERRIDE` exist for tests against a local loopback stand-in only (loopback http is
the only value accepted); they are not settings and `research-data.json` cannot reach them.

Stage outputs (`artifact_large`) placed on a Cloudflare R2 bucket do **not** use this plugin:
they go through the core `s3-compatible-v1` backend with a `cloudflare-r2` bucket profile, so
they work with this package absent.

Nothing should point at a real bucket until the owner has approved the R2 account and
billing (see `design/dated-data-storage.md` §8).
