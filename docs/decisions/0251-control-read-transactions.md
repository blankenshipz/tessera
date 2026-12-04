# ADR 0251: Control scans do not hold read transactions across a pass

## Status

Accepted. Follows ADR 0249 and ADR 0250; weakens no fail-closed bound.

## Context

After ADR 0250 shipped, a quiet hour still failed in a new pattern: bursts of two to four and a
half minutes about every eight minutes, with SQLite operational errors, executor heartbeat
give-ups, stale-executor periods and HTTP 503 from the control readiness probe (which opens the
database with a 2 s timeout).

Measured on the live host (read-only stack sampling and file listings, 180 samples over four
bursts): in every burst sample the stuck-campaign scanner thread was in the same stack, inside
its read snapshot, in the unknown-route slot-holder search (`slot_mismatch` -> `_held` ->
`unknown_route_slot_holders`), and it returned to its idle wait exactly when the burst ended. The
campaign runner was parked at the `COMMIT` of its `BEGIN IMMEDIATE`, the executor's heartbeat
thread was waiting on the lock, and a rollback `-journal` file was present during bursts and no
`-wal` or `-shm` file ever. Burst spacing matched the scanner's 300 s sleep plus the pass
duration. That search is an unindexed `json_extract` walk of `remote_execution.state` events
(`events` has no index on the route id) run once per open campaign and worker for the same
provider-wide route set, on a 9.2 GB database.

Reasoned, not measured: that a read lock held this long makes the writer's `COMMIT` wait and then
fail. None of the error strings seen read "database is locked", so the exact error text of the
failures is still to be collected from the next burst. The hold size was not reproduced on the
synthetic 200k-event database used for the tests here (the old path held its snapshot for 0.04 s
there), so the tests prove the structure (no transaction held across statements, bounded
statements, one search per pass), not a before/after gap in seconds.

The control database is in rollback-journal mode (WAL is deliberately not used: backup and
restore normalize snapshots to `journal_mode=DELETE`). In that mode a connection that holds a
read (SHARED) lock stops every writer from committing for as long as it holds it. ADR 0249 and
0250 moved scans out of `BEGIN IMMEDIATE` but several moved them into `_read_snapshot`, a
deferred read transaction, which keeps a writer from committing just as a write lock does. The
scanner thread sleeps 300 s after each pass, so its period is 300 s plus the pass duration.

## Decision

- Stuck scan: detection runs in autocommit (no transaction held across statements). Consistency
  is bracketed by the state fingerprint, computed before and after detection; a mismatch discards
  the plan and retries (at most two retries, then the project is not scanned that pass, nothing is
  written from the plan and the failure is recorded, see below). The heavy events scans are paged in windows of 5000 events
  on the `(project_id, cursor)` index, newest first.
- The write phase takes `BEGIN IMMEDIATE`, rechecks the fingerprint and applies the already
  computed plan; on a mismatch it rolls back and retries outside the lock. Detection is never
  called while the writer lock is held, and the write phase scans no events.
- The fingerprint covers only what detection reads, in derived form: the runner lease by holder
  and staleness (not by its expiry, which the runner rewrites every tick), execution leases by
  staleness at the pass's time (not by renewal times), and the newest cursor of only the event
  types detection reads, scoped to the project. Worker heartbeats and lease-renewal events cannot
  invalidate a slow detection. A heartbeat only feeds the slot-mismatch figures, which the next
  pass corrects.
- A project whose detection cannot settle within the retry cap is never skipped silently: it is
  counted as a scan failure and recorded as a `campaign.stuck_scan_failed` event (first and every
  tenth consecutive failure), and nothing is written from an inconsistent plan.
- The unknown-route slot holders are computed once per detection pass and reused for every open
  campaign and worker (`_held` and `slot_mismatch` take them as an argument; the default is the
  old per-call behaviour). The state fingerprint uses only the cheap table inputs of the slot
  holders and never runs that events search, so the write phase's recheck is short. A route end
  confirmed during a pass is picked up by the next pass.
- `EmitIndex.refresh` and the stage-rejection pre-check read in keyset-paged autocommit statements
  of at most 2000 events of the type (index `(event_type, cursor)`), not in one snapshot; the index
  watermark advances only after every page was read.
- The deploy upgrade command takes `extra_state_dirs` and backs up, verifies and migrates each one
  after the main state directory, so the local control plane no longer answers `schema_mismatch`
  after a schema bump.

## Not done

- Follow-up (b): an expression index on `json_extract(payload_json,'$.id')` for
  `remote_execution.state` events (or a persisted per-route confirmation marker) would remove the
  search outright. It needs a schema migration and an index build on a 9.2 GB database, so it is
  not done here; with one search per pass the cost is bounded but still a full walk per unknown
  route.

- WAL would make readers and writers independent, but it conflicts with backup and restore, which
  normalize to rollback-journal mode; recommended as a separate decision with its own recovery
  change, not made here.
- Other whole-log statements remain, each now a short autocommit read but unbounded in size:
  `campaign_salad_slots.executor_report`, `campaign_bookkeeping_hold.replay_requested` and the heavy
  guard readout's events query. `release_waiters_ahead` still reads the waiting ids in one pass
  under the runner's write lock.
- The `campaign_stuck_findings.code` constraint does not list `blocked_past_bound`, which the
  detection can emit; writing it raises an integrity error and fails that project's scan (the same
  class of gap as `salad_slot_mismatch`, fixed by schema 93). Needs a table-rebuild migration.
- The deploy step "a failed health check still reports the executor restart step" is not done; it
  needs a change in the service start logic.
