# 0245 — Platform storage: remote objects by reference and licensed data

## Status

Numbered 0245 at the replay onto platform main v0.122.0 (a placeholder on its branch). It builds on
the research-data stack (ADR 0192, ADR 0194 and the connectors and dated rows ADR 0199). Schema 95,
which was 94 on its branch.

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
