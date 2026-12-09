# ADR 0265: Backups hold up to 4096 project-artifact objects in a 4 MiB manifest; a failed step records a StoreError's message

## Status

Accepted. No schema change and no migration. Raises two recovery bounds together and amends
[ADR 0099](0099-deploy-upgrade.md) item 8 (failure details) for `StoreError` only. The
per-object cap (16 MiB), the backup byte bound (`--max-backup-bytes`) and the recovery deadline
are unchanged.

## Context

`tessera deploy-upgrade` halted at its services-stopped backup with
`backup_failed (StoreError)` after 261 s on a 12.3 GB control database. The receipt records
only the exception type, so the cause is inferred, not proven:

- `recovery.MAX_BACKUP_OBJECTS` was 1024. A backup refuses a database with more
  project-artifact placements than that (`Backup exceeds its project artifact object count
  limit.`), and a restore refuses a manifest declaring more.
- The last good backups declared 981 and 993 objects, and Salad segments keep adding a few
  objects each, so the count very likely crossed 1024 between them and this deploy.

The same bound would refuse every later backup and restore, so it is a standing operational
risk, not only a deploy problem. And because the failure detail had no message, a deploy
window was spent without knowing which bound refused.

## Decision

1. **Object cap 4096, manifest bound 4 MiB, raised together.** `MAX_BACKUP_OBJECTS` goes from
   1024 to 4096 (about 4x today's ~1000) and `MAX_MANIFEST_BYTES` from 1 MiB to 4 MiB. Every
   use reads the constants: the `LIMIT cap+1` placement and legacy queries, the backup refusal,
   and the restore-side manifest checks on `objects` and `legacy_artifact_ids`. The retention
   reader of bundle manifests (`storage_retention_backups`) now uses recovery's manifest bound
   instead of its own 1 MiB copy, so it never refuses a manifest restore accepts. Its bound for
   the separate deploy-upgrade pre-migration `snapshot-manifest.json` stays 1 MiB.
2. **A `StoreError` failure detail carries its message.** `deploy_upgrade._failure` appends
   the message of a `tessera_control.store.StoreError` (recovery raises the same class, and
   subclasses count): `backup_failed (StoreError: Backup exceeds its project artifact object
   count limit.)`. These messages are fixed operator sentences. To keep them safe in a receipt,
   whitespace (newlines included) is collapsed to single spaces, any token that starts with
   `/` at a word boundary is replaced by `<path>`, and the result is cut to 160 characters. Any
   other exception type still records the type only, because its message can carry a path or a
   secret.

## Arithmetic

Compact JSON, sorted keys, as `backup_state` writes the manifest. Each `objects` entry has an
`artifact_id`, four 64-hex fields (`tenant_namespace`, `project_namespace`, `object_key`,
`sha256`), `size` and `availability`.

| Item | Bytes |
| --- | --- |
| One entry, real id (`artifact_` + 32 hex, 41 chars) plus comma | 430 |
| One entry, longest id restore validates (200 chars) | 589 |
| One legacy id, 200 chars, quoted, plus comma | 203 |
| Worst case at the old cap: 1024 entries + 1024 legacy ids, all 200-char ids | 811,345 (77% of 1 MiB) |
| Worst case at the new cap: 4096 + 4096, all 200-char ids | 3,244,369 (77% of 4 MiB) |
| Realistic at the new cap: 4096 real entries, no legacy ids | 1,761,618 |
| The 1500-placement test backup | 645,338 |

Keeping 1 MiB would allow at most 1,048,576 / 430 ≈ 2438 real entries. Rounded down, that is
2048: only about 2x headroom, and a worst-case manifest of 2048 entries (about 1.6 MB) would
no longer fit. So the old pair was consistent only at 1024, and the bounds must move together.
4096 with 4 MiB keeps the same 23% worst-case margin the old pair had. A test builds that
worst-case manifest and checks it fits with at least 20% margin.

Memory and time: the rows load as a list of at most 4097 small dicts, and the manifest (at most
4 MiB) is read and parsed once. That is a few MB, small next to the streamed snapshot. Object
copies stay limited by the byte bound and its scaled deadline, which this change does not
touch.

## Consequences

- Backups and restores of up to 4096 placed objects (and up to 4096 legacy artifact ids)
  succeed. More is still refused with the same message as before.
- At the recent growth rate, 4096 is months of headroom, not permanent. The next raise should
  either keep this table's ratio (both bounds together) or stream the object list out of the
  manifest.
- A deploy-upgrade receipt now says which recovery bound refused. Receipts from before this
  change still show only `(StoreError)`.

## Verification

`tests/test_recovery_object_count_limit.py`:
- 1500 real placements back up, read back through manifest validation (and the retention
  reader), and restore.
- With the cap patched below the count, backup, manifest read and restore are refused with the
  existing messages.
- A worst-case manifest at the cap fits the bound.

`tests/test_deploy_upgrade_bounded_memory.py` pins the real bounds (4096 objects, 4 MiB) and
checks that 4097 placements are refused before any row is checked. `tests/test_deploy_upgrade_followups.py` checks the
`StoreError` detail (one line, `<path>`, 160 characters) and that other exception types stay
type-only.
