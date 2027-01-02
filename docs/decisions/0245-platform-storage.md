# 0245 — Platform storage: remote objects by reference and licensed data

## Status

Numbered 0245 at the replay onto platform main v0.122.0 (a placeholder on its branch). It builds on
the research-data stack (ADR 0192, ADR 0194 and the connectors and dated rows ADR 0199). Schema 100
(renumbered at merge; 94 on its branch).

Proposed. Implemented, unreleased: reference rows and backup by reference, the core
`s3-compatible-v1` backend, bucket profiles in `storage-backends.json`, the built-in
`platform.artifacts` research-data provider, licence policies with an owner-only decision
and revoke, the licensed-input admission gate, and the rule that keeps licensed data off
shared compute. One additive schema migration (three new tables); no existing table, CHECK,
spec field, receipt field or published JSON Schema changes.

## Context

Dated research data (raw vendor payloads, append-only row logs, cuts) and large lease
outputs outgrow the control database and the local disk, and they need a durable copy off the
machine. Some of that data is licensed: a vendor's terms decide where copies may live, how
many there may be, how long a bucket lock may hold them, and that they are deleted when the
licence ends. Backups must not copy the bytes, and backup, restore and the prune gate must
stay offline.

A third-party compute provider (Salad) runs on shared hardware the operator does not
control. Licensed data must never be sent there, whatever the provider trust setting says.

## Decision

**References, not copies.** A remote object is a `storage_object_refs` row: organization and
project, backend kind, bucket profile id, hashed tenant and project namespaces, an opaque key
derived from the reference id, sha256, size, retention class, state, lock mode and
retain-until, data class and licence label. Keys never contain a connector, file, project or
licence name. Errors carry the backend kind, profile id and opaque key only.

**Backup by reference.** A backup with references records one aggregate per backend kind
(count, total size, digest over the sorted reference tuples), checked against the copied
database. Backup, restore and the prune gate make no network calls. A restore marks every
reference `held` and `unverified`; `tessera storage verify-refs --release-held` releases them
only when every reference passes a hashed read.

**One S3-compatible backend.** `s3-compatible-v1` (SigV4, no SDK) covers the S3-compatible
providers. Uploads stream in parts with per-part digests; no bytes enter SQLite and no write
transaction is held during network I/O. Backend errors are classified once (`integrity`,
`not_found`, `lock`, `transport`, `server`, `client`); only transport and server errors leave
an upload open to resume. An open upload that goes stale is settled (`completed` when a HEAD
proves the object, otherwise `expired`). Publishing the same object again returns its
existing reference.

**Bucket profiles are operator configuration.** `storage-backends.json` (0600, strict, unknown
keys refused, credential references only, no public bucket, no compute-provider host) maps
each retention class to a profile; modules and connectors never pick a bucket or key. The
deploy check validates it.

**Licensed classification comes from the connector.** A connector declares a licence label.
The labels `unlabelled`, `us-gov-public`, `public-domain`, `cc0` and `synthetic` are not
licensed; every other label is. A licensed connector must be listed in the provider settings
with the same label, or nothing of it is placed; an unknown connector is refused. All of a
licensed connector's objects (raw blobs, journals, row-log segments, cuts drawing on it) are
placed `dated_licensed`. This changes the earlier rule that a connector's declared label is
vocabulary only: for placement and compute admission it is now binding, and an operator can
only tighten it.

**One gate, inside the reservation.** Every placement calls the admission gate within the
`BEGIN IMMEDIATE` transaction that reserves it, on the same connection: the policy lookup,
the cloud-copy count and the reservation are one atomic step. A licensed placement needs the
one owner-approved policy for its label (allowed providers and regions, private target,
never a compute provider, copy limit, lock no longer than `max_lock_days`, never a
compliance lock). Agents read and propose policies; approving, rejecting and revoking are the
owner's. A revoke stops licensed placements under the label at once; the policy's
`on_cancel` binds the reconcile job.

**Licensed data stays off shared compute.** A label is licensed for compute when a connector
declared it for rows in a dated-rows cut, or when a snapshot or output carries it, unless it
is one of the public labels (`licensed_labels.PUBLIC_LICENCE_LABELS`). No licence policy is
needed: a policy governs where licensed data may be placed, not whether it is licensed. A
lineage that cannot be read counts as licensed (`unknown-lineage`). Labels follow lineage as
ADR 0113 labels do. A stage,
data ticket or workload route with licensed inputs is refused for any provider that is not
the operator's own capacity (registered with `third_party` false), before any lease, with
`licensed_input_refused`. The check runs first in `check_stage_inputs` (submit, approve,
reserve, placement: a permanent `license_label` skip) and in `provider_admits` (the runner's
input check, retry re-admission, tickets, workload routes). No trust setting lifts it.
(Amended: [ADR 0354](0354-governed-gpu-runtime-and-custody-tiers.md) admits dedicated machines, and
[ADR 0358](0358-owner-approved-shared-compute-and-longer-upload-urls.md) shared compute, where an
owner-approved licence policy names that tier. The default is still refusal.)

## Consequences

- Licensed connectors need explicit operator configuration and an approved policy before any
  of their data leaves the machine; misconfiguration fails closed.
- A campaign that reads licensed data cannot use Salad or any other third-party provider. It
  runs on the operator's own capacity or not at all.
- Every snapshot label that is not a public label is licensed for compute, with or without a
  policy. A snapshot carrying a permissive label such as an open-source licence is therefore
  also kept off shared compute; add a label to the public set only through a reviewed change.
- Scheduling of the scrub and reconcile jobs, versioned deletes after retain-until, and
  per-object audit of licence deletions remain future work.

## Alternatives considered

- **Classify by operator listing only.** Rejected: an unlisted licensed connector was placed
  as public.
- **Check the policy, then reserve in a second transaction.** Rejected: two publishes could
  both pass the copy limit.
- **Express the Salad rule as a trust level or label allowlist.** Rejected: settings can be
  widened; licensed data on shared compute must be impossible, not merely unconfigured.

## Amendment 2026-12-21: stage outputs on `artifact_large`, Cloudflare R2 profiles

No schema change (schema 100 already has every column used below); no new event type, receipt
field, HTTP route, MCP tool or published JSON Schema.

**Stage outputs get an additional verified copy.** `artifact_large` gets its first consumer
(`stage_output_storage`). When the operator places `artifact_large` on a profile in
`storage-backends.json`, `tessera storage place-stage-outputs` (or
`StageOutputPlacementJob.run_batch`) copies the outputs of succeeded stage attempts there
through the publisher and reads each back hashed (`verify_level='sha256'`). The copy is
digest-addressed (`logical_name` is the sha256, scope `stage-output:<campaign>:<stage>`,
`private_derived`, no licence label) under the usual opaque key, so no campaign, stage or file
name reaches the provider. `artifacts.content` stays the local copy; nothing local is pruned.
Without the placement key nothing touches the network. The runner is not changed: placement
is an idempotent job, outside every runner tick and write transaction; scheduling it is
future work with the other storage jobs.

**Licensed stage outputs stay local.** An output whose recorded labels or lineage carry a
licensed label, or whose lineage cannot be read (`unknown-lineage`), is `held_local`. The
stage-output admission gate repeats that check inside the reservation transaction (labels are
add-only, so a label added in between is seen), refuses `artifact_large` marked licensed or
labelled and a non-private profile, then runs the licensed-input gate, which refuses
anything licensed outside `dated_licensed` as before. The class itself is gated: the
publisher refuses `artifact_large` unless the admission is the stage-output gate. Labels can
still grow after placement (a re-run merges output labels; snapshot labels are revisable):
such an output reads `placed_licensed_violation` in status, is listed as a failing outcome by
every `place-stage-outputs` run (stages with an off-box copy are classified page by page
until the cap on listed violations is exceeded; `violations_truncated` then says that more
exist) and is refused by
`fetch_stage_output`; its off-box copy is
not deleted automatically (an owner decision). A policy-governed lane for licensed outputs
would need its own decision.

**Cloudflare R2 profiles are tied to the R2 endpoint.** A `cloudflare-r2` profile must use the
account S3 API host (`<32 hex>[.eu|.fedramp|.us].r2.cloudflarestorage.com`), region `auto` and
lock `none` and cloud `cloudflare`; an R2 host under another provider label and any `*.r2.dev`
host are refused, so a licence policy that allows or excludes `cloudflare-r2` cannot be
sidestepped by the label. Hosts under `.amazonaws.com`, `.backblazeb2.com` and `.wasabisys.com`
are likewise refused under any label but their own. This binding is by host name only: a
provider reached through a CNAME under `s3-other` cannot be detected, and the other labels'
`cloud` values remain operator-declared.
`artifact_large` must be placed on a `private` profile. R2 implements neither
`GetBucketPolicyStatus` nor `GetObjectLockConfiguration`, so the binding check sends no probe
for R2 and reports `public: null` ("not verifiable through the S3 API"), never verified-private.
Whether licensed placement on R2 should also need an explicit owner attestation is open.

**Publish confirmation needs the digest.** A HEAD confirms a publish (and settles a stale
upload) only when both the size and the recorded sha256 metadata match. A single PUT whose
reply was lost is checked with one HEAD before it is aborted, so an object it did write is
finished rather than orphaned.

**An unprovable abort stays tracked.** A reference becomes `aborted` only when nothing can be
left on the backend: the provider refused the write, a HEAD found nothing, or a DELETE was
accepted. Otherwise the reference stays `publishing` and its upload record says `aborted` (an
*unconfirmed abort*; both states already exist, so there is no schema change). It counts as a
licensed copy and is listed by the licence-cancel plan and `reconcile`; `delete`,
`reconcile --settle-uncertain` and a publish of the same object resolve it. A stale upload
whose HEAD fails stays `open`, and an unreadable 200 reply to CompleteMultipartUpload is
retryable, never proof of absence.

**Errors carry a closed S3 code.** A failed reply is reported as `HTTP <status> (<Code>)` with
the code from a fixed allowlist (else `other`); the provider's message, resource and request
id are never read. httpx's request-URL log lines are reduced to the scheme.

**Presigned URLs are a primitive only.** `S3CompatibleClient.presigned_url` (GET, HEAD, PUT,
DELETE; 1 s to 7 days; redacted `repr`) exists for verification; no product path issues one,
and a licensed reference is never presigned (`presign_licensed_refused`).

**The optional `cloudflare.r2` research-data plugin keeps licensed data local.** For a
connector whose declared label is licensed or cannot be classified, and for a cut whose
manifest names such a source, sync and publish are no-ops (`skipped: licensed_local_only`) and
reads use local files only, without any request. Pulling such a cut is refused.
[ADR 0357](0357-licensed-data-in-private-r2-and-worker-staging.md) amends this with an opt-in.
Licensed data leaves the machine only through `platform.artifacts` under an approved policy.
Stage outputs never use the plugin; they work with it absent.

**Real buckets.** `tessera deploy-check` stays offline and reports
`config.storage_stage_outputs` and `config.storage_r2_plugin` as well. `tessera storage
preflight --profile ID [--presign]` is an opt-in probe (one synthetic canary, at most 12
requests for R2, no retries, always cleaned up). Running it against a real bucket needs an
owner-approved account, bucket and token and an explicit request; the tests run it against a
local loopback stand-in only.

