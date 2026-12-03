# ADR 0250: More control write-lock holders shortened, and idle sweeps that wait for change

## Status

Accepted. Follows ADR 0249; weakens no fail-closed bound.

## Context

ADR 0249 listed event-table scans that still ran under the control writer lock. A synthetic
database (one project, 7 campaigns, 300k events of mixed types, 2k attempts, 1k grants) was
built with the repository's own schema to measure them. Each figure is the lock hold of one
call; absolute times on a real database will differ, but cost scales with the number of events
of the scanned type. `events` is indexed only by `(project_id, cursor)` and
`(event_type, cursor)`, so every `json_extract` predicate still reads every row of its type.

| Holder | Measured hold | Frequency |
| --- | --- | --- |
| `release_waiters_ahead` (per-candidate correlated EXISTS) | ~300 ms | per waiting stage, every tick |
| `unclaimed_proof` (reads and parses every route state) | ~90 ms | per Salad recovery or no-claim proof |
| no-start recovery evidence scans | ~85 ms each | rare |
| `emit_once` miss over a large event type | ~60 ms | several times per tick |
| `create_claimed` | ~10 ms | per Salad attempt |
| `release_expired_terminal_grants` | ~10 ms at 500 grants | every tick |
| `acquire_execution_lease` and trust fields | not a suspect (indexed) | |

No single holder reaches seconds at this size. A real lock of tens of seconds is therefore
either a much larger event log or the sum of many such transactions in one 2 s tick (the
runner opens about eight write transactions per tick). This was not reproduced on a real
database.

## Decision

- `release_waiters_ahead` reads the waiting attempt ids once and intersects, instead of one
  correlated scan per candidate; with no candidates it never reads events.
- `emit_once` checks an in-process index of committed events per (project, event type,
  campaign), filled on a separate read connection and warmed before the write lock where the
  call allows. A cached hit is confirmed by a primary-key lookup in the caller's transaction;
  a miss re-checks only events newer than the index's watermark. A cold or stale index can only
  cause a miss that is re-checked exactly, never a false hit, so nothing is emitted twice or
  skipped; patterns it cannot answer exactly use the original query.
- `unclaimed_proof`, `create_claimed` and the no-start evidence scans start at a cursor floor:
  the operation's `execution.package_prepared` event or the task's `task.created` event, which
  are written in the same transaction as the rows a route state or claim needs. With no such
  event the floor is 0 and the scan is the old full scan.
- The runner's two reconcile sweeps (idle releases and reconciled-unknown settlement) are
  backstops for state that already changed. After a full cycle that found nothing they wait
  until a cheap marker moves (newest event cursor, campaign count and newest change, and the
  per-status counts and newest change of attempts and grants) or 120 s pass, instead of taking
  a write lock and scanning events every 2 s on an idle fleet.
- The stuck-campaign fingerprint also covers the provider-wide Salad slot holders and the
  per-worker executing counts that `slot_mismatch` reads, so another project's slot change
  while the scan waits for the lock forces re-detection.

## Not done

- A partial expression index on the operation id of route states, and a persisted marker for
  waiting-release attempts, would remove these scans outright; both need a schema migration.
- Still scanning under the lock: the cold path of `emit_once` (one full read per key per
  process), `freed_by_pause` (~6 ms), `release_expired_terminal_grants` (its scan of
  `external_operations` has no `grant_id` index), and the drive of blocked or
  delegation-lapsed campaigns every tick, which loads and verifies each spec.
- The standing-approval scheduler and the stuck scan's own detection were not changed.
- Found, not fixed (needs a migration): the `campaign_stuck_findings.code` CHECK does not list
  `salad_slot_mismatch`, so writing that finding raises an integrity error, the project's scan
  fails and a `campaign.stuck_scan_failed` event is recorded.
- `EmitIndex` never evicts entries (finished campaigns included) and its 200k cap counts parsed
  payloads, not bytes; each time the total crosses the cap the whole cache is cleared and refilled,
  which is slower than the old query until it fills again.
- The stuck scan now repeats the slot-ledger reads (`_held`) once per scan, under the lock, to
  fingerprint them; this cost is not part of the figures above, and the figures come from a
  throwaway script that is not committed.
- The idle sweeps count a cycle as whole only when both the idle-release cursor and the
  reconciled-unknown cursor sit at the start of their rotation, before and after the pass, and no
  store-busy path was hit; with more than 20 reconciled-unknown candidates every page is visited
  on consecutive ticks.
- The idle marker counts campaigns by status (as it does attempts and grants), because a
  campaign can be set to `blocked` without its `updated_at` moving; a fresh runner has no marker
  and always does one full pass first, so a campaign blocked before a control restart is swept
  at once and the quiet wait only applies after that pass.
- Pre-existing and unchanged: `test_grant_lifetime.py::test_a_store_refusal_of_a_replayed_grant_issue_is_recorded` fails on the previous branch head too.
