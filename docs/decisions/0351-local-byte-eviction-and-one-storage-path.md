# ADR 0351: Evicting local bytes behind a verified remote copy, and one storage path

## Status

Proposed, design only. Nothing here is implemented: no local byte is evicted, no table or
column is added, and the `cloudflare.r2` plugin is unchanged. Each part needs its own accepted
change, with tests, before any code acts on it. Extends
[ADR 0245](0245-platform-storage.md) (platform storage and its stage-output amendment) and
[ADR 0094](0094-storage-retention-policy.md) (retention).

## Context

- Stage-output placement adds a verified copy on the `artifact_large` bucket profile. The local
  bytes stay in `artifacts.content`, so placement does not free disk. Every backup is a full
  copy of the database, so the same bytes are also paid for once per kept backup.
- Two storage stacks write to object storage. `platform.artifacts` records each object in
  `storage_object_refs`, which `verify-refs`, `reconcile`, the licence gate and format-3 backups
  read. The optional `cloudflare.r2` plugin has its own client, key layout and digest indexes
  outside that table, so none of those checks covers its objects.

## Decision 1 (proposed): evict local bytes only behind a proven copy

**What may be evicted.** The bytes of a succeeded stage output in `artifacts.content`, and never
its row: id, digest, size, manifest and lineage stay. Large outputs, whose bytes are in
`snapshot_chunks`, are the ones worth evicting, but placement does not read them yet; placing
them comes first.

**Conditions.** All are checked again inside the transaction that evicts:

1. An `active`, not `held`, reference names the same digest and size, at `verify_level='sha256'`.
2. That hashed read is recent (proposed: within 7 days) and at least one later scrub passed too.
   One read right after the upload proves the upload, not the storage.
3. The output is old enough by policy, and no live campaign, unfinished composition, open
   review, retention hold or project binding uses it.
4. The stage does not classify as licensed now. A licensed output has no permitted remote copy,
   so its local bytes are the only ones.
5. A verified format-3 backup taken after the placement exists, and retention can read that
   format. Older backups still hold the bytes; they do not replace this condition, because they
   age out.
6. The operator turned eviction on in the retention policy. It is off by default, a dry run
   lists the plan, and an apply names the plan digest, as every retention deletion does.

**A visible marker, so a schema change.** `content` is `NOT NULL`, and an empty `content` with a
non-zero size already means "the bytes are in the chunk store" (`is_large_artifact`). Eviction
must not reuse that shape. It needs an explicit per-artifact residency record that names the
reference and the time, written in the same transaction as the eviction. The schema version is
assigned when it is built.

**One read path first.** Many call sites read artifact bytes directly: download, manifest
completion, snapshot composition, custody reads, cancellation checks and project storage. Before
any eviction, all of them go through one resolver: local bytes, else chunk store, else a hashed
read of the reference into a bounded local staging file. A remote read never runs inside a write
transaction or a runner tick. A failed read is a typed, retryable refusal, never empty bytes.

**The reference becomes load-bearing.** Once the local bytes are gone, the reference is the only
copy. Therefore `tombstone` and licence deletion must refuse or first rehydrate, a
`degraded` or missing object is a critical alert and not a warning, and the profile cannot be
removed from `storage-backends.json` while an evicted artifact depends on it. A label that turns
licensed later must first rehydrate the bytes locally; the off-box copy is then the owner's
decision, as today.

**Rehydration is the undo.** A command restores the bytes from the reference, checks the digest
and removes the marker. A release that evicts must ship it, and `deploy-rollback` must refuse a
release that does not know the marker.

**Space.** Evicting rows frees pages inside SQLite, not disk. The file shrinks only after
`tessera db compact`, which needs the service stopped and room for a second copy. The disk
report should show evictable and evicted bytes separately from free space. New backups shrink
once the pages are compacted.

**Order of work.** Format-3 retention; placement of chunked outputs; a scheduled scrub; the
resolver with no eviction; the marker and rehydration; then eviction, first as a dry run.

## Decision 2 (proposed): retire the plugin's storage path for `platform.artifacts`

`platform.artifacts` with a `cloudflare-r2` bucket profile becomes the only way to place research
data on R2. The plugin's separate path is retired in steps, each reversible until the last:

1. **Announce.** Documentation names `platform.artifacts` for new instances, and `deploy-check`
   warns when `research-data.json` names `cloudflare.r2`. Nothing stops working.
2. **Migrate by copying.** An operator command publishes the local working copy through
   `platform.artifacts`, which records references and runs the licence gate. A missing local
   file is first pulled and hashed by the plugin. Objects are not adopted in place: the plugin's
   keys contain connector ids and cut ids, and platform keys must be opaque. The command is
   idempotent and resumable, and leaves a receipt.
3. **Prove.** `verify-refs --level sha256` passes for every new reference, and each log, custody
   directory and cut read back through `platform.artifacts` matches the local digests.
4. **Switch** the provider in `research-data.json`. The plugin's objects stay untouched as the
   way back.
5. **Remove** the plugin after one release with no instance configured on it. Deleting its old
   objects is a separate owner decision with a listed plan; nothing deletes them automatically.

The plugin refuses licensed data, so a migration never meets a licensed object there. A connector
that turns out to be licensed goes through its approved policy or stays local.

## Consequences

- Until Decision 1 is built, placement costs bucket storage and saves no disk. Disk relief comes
  from retention and compaction.
- After it, the bucket is part of the system of record for evicted outputs: an outage or lost
  credential delays reads that are local today, and a restore needs the bucket as well as the
  backup.
- Decision 2 leaves one key layout, licence gate, verifier and backup format, at the cost of one
  re-upload per instance that uses the plugin.

## Alternatives considered

- **Evict right after the first readback.** Rejected: it proves one read, and no backup yet
  records the reference.
- **Delete the artifact row and keep only the reference.** Rejected: manifests, lineage and
  receipts name the artifact id.
- **Treat empty `content` as "remote".** Rejected: it already means "chunked", and a reader that
  does not know the new meaning would report corruption.
- **Keep local bytes and only drop old backups.** That is today's behavior, and it stays the
  default. It does not bound the live database.
- **Adopt the plugin's objects by writing references for them.** Rejected: their keys are not
  opaque, and no licence admission was recorded for them.

## Open questions for the owner

- The minimum age and the scrub interval before eviction, and whether one bucket is enough or a
  second provider must hold a copy first.
- Whether any instance uses `cloudflare.r2` today. If none does, steps 2 to 4 of Decision 2 can
  be dropped.
