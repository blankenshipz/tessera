# Platform storage: remote objects by reference

Status: developer alpha, not yet released. Nothing here is configured by default; without
`storage-backends.json` every existing path behaves exactly as before. The decision record is
a pending ADR draft (`docs/decisions/0245-platform-storage.md` in the source tree).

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
  `completed` when a HEAD proves the object, otherwise `expired`.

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
      "prefix": "garage",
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
tessera deploy-check        --state-dir STATE                # also validates the profiles file
```

`verify-refs` is the post-restore check: it reads every live reference (hashed by default)
and exits 1 with `storage_refs_unrestorable` and the opaque ids of anything missing or
mismatched. With `--release-held` (sha256 only) it clears `held` on every reference once all
of them verified, so deletions a licence requires can go ahead; a partial pass releases
nothing. `deploy-check` reports `storage-backends.json` as one finding: absent (skipped),
invalid (fail, naming the field), or valid with any missing credential files (warn). A
placeholder example is `docs/examples/storage-backends.example.json` in the source tree. `reconcile` compares references with the bucket listing (missing, size
mismatch, orphans) and changes nothing. No storage job is scheduled.
