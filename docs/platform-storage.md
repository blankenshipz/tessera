# Platform storage: remote objects by reference

Status: developer alpha. Nothing here is configured by default; without
`storage-backends.json` every existing path behaves exactly as before. The decision record is
[ADR 0245](decisions/0245-platform-storage.md).

## What it adds

- **References, not copies.** A large object on a remote backend is a row in
  `storage_object_refs`: backend kind, bucket **profile id**, hashed tenant and project
  namespaces, an opaque key, sha256, size, retention class, state, lock mode and
  retain-until. Bucket keys never contain a connector, file or project name.
- **Backup by reference.** When references exist, backups use manifest format 3: one
  aggregate per backend kind (count, total size, digest over the sorted references), checked
  against the copied database. Formats 1 and 2 are unchanged. Backup, restore and the prune
  gate make no network calls. A restore leaves every reference `held` and `unverified`.
- **`s3-compatible-v1`**, one backend kind for Backblaze B2, Cloudflare R2, AWS S3, Wasabi
  and other S3-compatible services: SigV4 (no boto3), streamed multipart uploads with
  per-part digests and resume, hashed reads, ranged reads after a verified read, delete
  that defers while an object lock holds.
- **`platform.artifacts`**, a built-in research-data storage provider: the usual local
  working copy, plus raw blobs, journals, row-log segments and cut files placed by
  reference under the `dated_record`, `dated_licensed` and `dated_cut` classes, with
  hash-checked read-through.
- **Licensed classification from the connector.** Whether a connector's data is licensed
  comes from the licence label the connector declares, never from operator settings alone.
  A connector declaring a licensed label must be listed in `licensed_connectors` with that
  same label, or nothing of it is placed (`licensed_connector_not_configured`,
  `licence_label_mismatch`); an unknown connector is refused (`licensed_connector_unknown`).
  Its raw blobs, journals and row log are all placed `dated_licensed`. The labels that are
  not licensed are `unlabelled`, `us-gov-public`, `public-domain`, `cc0` and `synthetic`.
- **Licensed-input admission.** Every placement passes the admission gate, in the same
  database transaction that reserves it (two concurrent publishes cannot both pass a copy
  limit). A licensed placement needs an owner-approved licence policy and passes a hard
  check (allowed providers and regions, private target only, never a compute provider,
  cloud-copy limit, lock no longer than the licence allows, never a compliance lock).
  Refusals are typed codes.
- **Licensed data never reaches shared compute.** A campaign stage, data ticket or workload
  route whose inputs carry licensed data (a connector-declared licensed label in a dated-rows
  cut, or any snapshot label that is not a public label, followed through lineage; an unreadable
  lineage counts as licensed) is
  refused for any provider that is not the operator's own capacity, Salad included, before
  any lease, with `licensed_input_refused`. Placement records it as a permanent
  `license_label` skip. No trust setting lifts it.
- **Idempotent, bounded uploads.** Publishing an object that is already placed returns its
  reference. Only a transport or server (5xx) failure leaves an upload open to resume; a
  client (4xx) or integrity failure aborts it. An open upload that goes stale is settled:
  `completed` when a HEAD proves the object, otherwise `expired`; it stays open while the
  backend cannot answer. A failed publish whose object can be neither ruled out nor removed is
  an *unconfirmed abort*: it stays tracked and counts as a licensed copy until
  `reconcile --settle-uncertain`, a delete or a new publish of the same object resolves it.

## Configure bucket profiles

`<state>/storage-backends.json` (mode 0600, not a symlink):

```json
{
  "version": 1,
  "profiles": {
    "b2-private-primary": {
      "backend_kind": "s3-compatible-v1",
      "provider_label": "backblaze-b2",
      "cloud": "backblaze",
      "region": "region-1",
      "endpoint_host": "s3.region-1.storage.example",
      "bucket": "example-private-bucket",
      "prefix": "tessera",
      "audience": "private",
      "lock": {"mode": "governance", "retain_days": 365},
      "part_size_mib": 8,
      "credentials": {
        "access_key_id": "credential-ref:b2-key-id",
        "secret_access_key": "credential-ref:b2-secret"
      }
    }
  },
  "placement": {
    "dated_record": "b2-private-primary",
    "dated_licensed": "b2-private-primary",
    "dated_cut": "b2-private-primary",
    "artifact_large": "b2-private-primary"
  }
}
```

- Credentials are `credential-ref:` names only, read from `<state>/storage-backend-secrets/`
  (directory 0700, files 0600, no symlinks). Inline secrets are refused.
- `audience` is `private` or `shared`; a public bucket cannot be configured, and
  `check_binding` refuses one that turns out to be public.
- A host naming a compute provider (Salad) is refused.
- Object Lock on S3 and B2 requires bucket versioning. On a versioned bucket a delete adds a
  delete marker; removing the bytes needs a versioned delete after retain-until or a
  lifecycle rule (not automated yet).

To use it for research data, name the provider in `research-data.json`:

```json
"storage": {"provider": "platform.artifacts",
            "settings": {"project_id": "dated-data",
                         "licensed_connectors": {"vendor.feed": "vendor-x"}}}
```

## Licence policies

| Route | Who |
| --- | --- |
| `GET /data/licence-policies`, `GET /data/licence-policies/{id}` | `data:read` |
| `POST /data/licence-policies` (propose a new version) | `data:propose` |
| `POST /data/licence-policies/{id}/withdraw` (own proposal) | `data:propose` |
| `POST /data/licence-policies/{id}/approve`, `/reject` | instance owner only |
| `POST /data/licence-policies/{id}/revoke` (approved policy; the licence ended) | instance owner only |

A policy body: `licence_label`, `allowed_providers`, `allowed_regions`, `max_cloud_copies`
(1-5), `on_cancel` (`keep` or `delete`), `max_lock_days`, optional `notes`. Decisions name
`expected_policy_digest`. Approval supersedes the label's previous approved version. A revoke
stops every licensed placement under the label at once (`licence_policy_revoked`) until a new
version is approved; its reply carries `on_cancel`, which the reconcile job follows. Agent
MCP tools are read and propose only. The owner revokes with
`tessera data revoke-licence-policy`, or with `tessera_revoke_licence_policy` on a separate
operator MCP server started with `--licence-policy-revoke-tool` and the owner's own
credential. Static v2 manifest entries are in `docs/licence-policy-tools.manifest-v2.json` in
the source tree.

Gate refusal codes: `licence_label_missing`, `licence_policy_missing`,
`licence_policy_not_approved`, `licence_policy_revoked`, `licence_label_unexpected`,
`data_class_not_allowed`, `backend_not_allowed`,
`region_not_allowed`, `destination_shared_or_public`, `destination_salad`,
`cloud_copies_exceeded`, `lock_outlasts_licence`, `compliance_lock_forbidden`,
`destination_unknown`.

## Operator commands

```
tessera storage backends    --state-dir STATE            # profiles, no private details
tessera storage verify-refs --state-dir STATE [--level head|sha256] [--release-held]
tessera storage reconcile   --state-dir STATE --profile ID   # dry run
tessera storage place-stage-outputs --state-dir STATE [--dry-run] [--limit N] [--cursor C]
tessera storage placement-run --state-dir STATE [--limit N] [--max-batches N]   # for a timer
tessera storage stage-outputs --state-dir STATE              # read-only status per output
tessera storage preflight   --state-dir STATE --profile ID [--presign]   # network probe
tessera storage reconcile   --state-dir STATE --profile ID --settle-uncertain   # clean up failed publishes
tessera deploy-check        --state-dir STATE                # also validates the profiles file
```

`verify-refs` is the post-restore check: it reads every live reference (hashed by default)
and exits 1 with `storage_refs_unrestorable` and the opaque ids of anything missing or
mismatched. With `--release-held` (sha256 only) it clears `held` on every reference once all
of them verified, so deletions a licence requires can go ahead; a partial pass releases
nothing. `deploy-check` reports `storage-backends.json` as one finding: absent (skipped),
invalid (fail, naming the field), or valid with any missing credential files (warn). A
placeholder example is `docs/examples/storage-backends.example.json` in the source tree. `reconcile` compares references with the bucket listing (missing, size
mismatch, orphans) and lists unconfirmed aborts. It changes nothing unless
`--settle-uncertain` is given, which only removes or completes publishes that never became
live. Nothing is scheduled by default; stage-output placement is the one storage job with a
timer example.

## Scheduled stage-output placement

`tessera storage placement-run` copies succeeded stage outputs to the `artifact_large` profile
in one bounded run. It adds to `place-stage-outputs`:

- **Unconfigured is a no-op.** Without an `artifact_large` placement it prints
  `configured: false` and exits 0. It makes no request, reads no secret and writes no file.
- **Bounded.** At most `--max-batches` (default 20) batches of `--limit` (default 50) attempts,
  and no new batch after 30 minutes.
- **It continues.** The cursor is saved after every batch in `<state>/storage-placement/`, one
  file per organization and profile. When the index is exhausted, the cursor is cleared and the
  next run starts again at the oldest output, so failed outputs are tried again. Deleting a
  cursor file is safe; it only costs a rescan.
- **One bad output does not block the rest.** A run that a transport or server error stopped is
  resumed at the output that stopped it. When the same output stops three runs in a row, the
  third one moves the cursor past it and records `skipped_after_stops: 1`; it still exits 1. The
  next run continues with the outputs behind it, and the skipped output is tried again after the
  index wraps. A busy database (`busy`) or a provider that does not confirm size and sha256
  (`unconfirmed`) is not about one output: those stops do not count and never skip anything.
- **One at a time.** A second run, or a run during offline maintenance, is `skipped`
  (`run_busy`, `maintenance_busy`) and exits 0. A restored state directory is skipped too
  (`held_restore`): a held copy must not write to the live instance's bucket.
- **A receipt per run** in `<state>/storage-placement/receipts/` (0600, the newest 200 kept):
  times, `status`, `reason`, `exit_code`, batches, rows scanned, attempts, counts per outcome,
  closed codes, the cursor before and after, `skipped_after_stops`, and `violations_truncated`
  (more than 1000 licensed violations exist, so the count is a lower bound). It names no
  endpoint, bucket, object key, credential, URL, campaign, stage or file. It is written as
  `running` before the first batch, so a receipt that stays `running` is a run that was killed.

| `status` | Exit | Meaning |
| --- | --- | --- |
| `complete` | 0 | no failing outcome |
| `skipped` | 0 | `run_busy`, `maintenance_busy` or `held_restore` |
| `failed` | 1 | a failing outcome (`failing_outcomes`), or the configuration, database, state directory or receipt was unusable |
| `stopped` | 1 | a transport or server error, an unconfirmed publish or a busy database ended the run; the next one starts at the same output, or behind it when `skipped_after_stops` is 1 |

`complete` does not mean that everything was placed: a run that continues behind a skipped
output does not see that output. Check `counts`: `in_progress` is an upload
an earlier run left open (it is settled after about six hours), and `refused` and `held_local`
outputs stay local. `starved: true` means that the run hit the scan cap and attempted nothing,
for example behind a long stretch of licensed outputs; the cursor still moved, so the next run
looks further.

**Known limit: large outputs are not placed.** An output uploaded in chunks keeps its bytes in
the chunk store, not in `artifacts.content`. Placement reads only the latter, so it reports such
an output as `local_corrupt` although nothing is damaged, and every run that meets one exits 1.

The example units are `tessera-stage-output-placement.service` and `.timer` in
`deploy/systemd/` in the source tree: hourly, not enabled by default, not part of
`tessera.target`, and started only when the marker
`/etc/tessera/stage-output-placement.admitted` exists.

**Do not admit the timer on a live host before retention reads backup format 3.** The first
placed reference makes every new backup format 3. A retention release that cannot read that
format does not count those backups as restorable. The same applies to placing by hand.

Placement does not free disk: `artifacts.content` keeps every byte. Eviction is a design only
([ADR 0351](decisions/0351-local-byte-eviction-and-one-storage-path.md)).

## After a restore

A restore leaves every reference `held` and `unverified` without touching the network.
`GET /operator/health` then raises `storage_refs_held_after_restore` (warning) while any live
reference is held. To clear it, run
`tessera storage verify-refs --state-dir STATE --release-held` on the restored state directory;
it needs the profiles file and credentials, which a backup does not carry. A verify without
`--release-held`, or one that finds a missing or mismatched object, releases nothing and the
alert stays. The alert reads the database only, and a database without the table raises none.

## Checking a real bucket

`tessera storage preflight` is the only command that probes a bucket on purpose. It is never
run by `deploy-check`, a timer, the default tests or CI. Run it once before the first
placement, and again after changing a bucket, token or endpoint:

1. Get the owner's approval for the account, the bucket and its cost. Use a private bucket and a
   token limited to that bucket with object read, write and delete.
2. Write the profile and the credential files as above, then check them offline with
   `tessera storage backends` and `tessera deploy-check`.
3. Run `tessera storage preflight --state-dir STATE --profile ID`. Add `--presign` only to test
   presigned URLs too.
4. Exit 0 and `"ok": true` mean that every step passed. Otherwise `failed_step` and its `code`
   name the first failure. Check that `canary_removed` is `true`. If it is `false`, delete
   what is left under `<prefix>/v1/_preflight/` in that bucket by hand.

The probe is bounded: one synthetic 1 KiB random object, no research data, no retries and at
most 12 requests for an R2 profile (two more on other providers). It attempts to delete the
canary whatever step failed. The report names no host, bucket, key, credential or URL. On R2,
`public` is `null`: the S3 API cannot show that the bucket is private, so check public access
in the provider's console. No run against a real bucket is recorded in this repository yet.
