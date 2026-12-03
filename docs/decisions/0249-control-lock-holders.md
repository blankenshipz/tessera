# ADR 0249: Shorter control write locks and an honest retry bound

## Status

Accepted. Follows ADR 0248; weakens no fail-closed bound.

## Context

ADR 0248 bounds how long the executor waits for a control-database write lock. It does not
shorten the locks. `events` is indexed only by `(project_id, cursor)` and `(event_type, cursor)`,
so a predicate on `json_extract(payload_json, ...)` walks every event of the project or type. Code
that does such scans inside `BEGIN IMMEDIATE` holds the single writer lock for as long as the
scan runs. The holders below were found by reading the code, not by measuring a live database.

## Decision

- `stage_rejections.record`: the attempt lookup, the per-stage bound and the dedup check run on
  a read snapshot before any write lock. A bounded-out or duplicate rejection (the common case
  for a repeating refusal) never takes the writer lock. A real write re-checks only events newer
  than the snapshot.
- Stuck-campaign scan: detection and a state fingerprint run on a read snapshot; a project with
  nothing to report never takes the write lock. When there is something to write, the
  fingerprint is recomputed under the lock and the work is re-detected there if anything the
  detection read has moved. The fingerprint covers whole campaign, stage, attempt and Salad
  attempt rows, the latest grants and leases of the project's attempts, the runner lease, the
  scan settings and the newest event cursor of the log. When in doubt the scan detects again
  under the lock, which is the previous behavior.
- Idle-slot sweep: candidate attempts come from the attempts and campaigns tables first; the
  events probe is bounded per campaign instead of a correlated scan per attempt.
- `_launch_error_reported` was already narrowed (it scans only when an unknown observation
  exists) and is unchanged.
- A refusal stays a refusal: the denial record in `Store._mutate` is best effort and can never
  replace the Forbidden or Conflict being raised.
- The retry helper retries only lock or busy errors (`database is locked`, SQLITE_BUSY or
  SQLITE_LOCKED). Read-only, disk-full and cannot-open fail at once.
- Retries use a fresh idempotency key; this is safe because a failed attempt rolls back whole.
  Give-up and retry journal entries name the lease or attempt id. The `_Keepalive` thread
  appends to the journal.
- Honest worst case per write: the budget is checked before each backoff, so the last attempt
  can start just under 12 s and wait about two 2 s lock waits (`BEGIN IMMEDIATE`, `COMMIT`):
  about 16 s, not 12 s, and still below the old 45 s per statement. The 16 s counts only lock
  waits and backoff; it leaves out the call's own run time (for example a rejection's snapshot
  scan).

## Not done

Other scans under the writer lock remain, ranked by likely hold time: `release_waiters_ahead`,
the `emit_once` family (about 25 runner sites), `release_expired_terminal_grants`, Salad
unclaimed-proof helpers, `acquire_execution_lease` trust fields, and cancel and no-start
recovery. Removing them needs a persisted marker or an events index (a schema change) and is
follow-up work. The backoff sleep is not stop-aware, so a keepalive stop is bounded by its join
timeout. With six or more held leases and a lock that never clears, a keepalive beat can still
exceed the lease window.
