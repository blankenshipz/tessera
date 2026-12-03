# ADR 0248: Bounded retry for the executor's liveness writes to control

## Status

Accepted. Narrows the Salad executor's keepalive behavior (ADR 0212, ADR 0241); weakens no
fail-closed bound.

## Context

With several concurrent campaigns the Salad executor's heartbeat, lease renewal and rejection
record are each one short `BEGIN IMMEDIATE` write to the shared control database. Every control
connection waits up to 45 s for a competing writer (`CONTROL_BUSY_TIMEOUT_SECONDS`). The
executor's pass is serial, so a few stalled writes in a row spent most of a 150 s lease window
waiting; leases lapsed before a route could start and the attempt retried. Failures were only
journaled by class name.

The database stays in rollback-journal mode: backup and restore normalize snapshots to
`journal_mode=DELETE` and reject WAL sidecars, so WAL is not an option here.

## Decision

- These three writes run through `retry_control_write` (`control_write_retry.py`): at most 2 s
  of lock wait per attempt, at most 6 attempts and 12 s in total, with jittered exponential
  backoff (0.1 s base, 1.5 s cap). Only `sqlite3.OperationalError` is retried.
- A write that succeeds after a retry is journaled `control_write_retried`. A write that gives
  up journals `control_write_gave_up` (kind, attempts, seconds) and re-raises the original error,
  so the existing transient handling and caps (`MAX_CONSECUTIVE_RENEWAL_FAILURES`) still apply.
- A retry repeats the same call; the store re-checks authority, epoch, grant and hard expiry in
  each attempt. Refusals (Conflict, Forbidden, NotFound) are never retried. No lease is extended
  beyond its hard expiry, epoch or grant.
- The renewal-loop work for running leases (refusal memory, transient cap) is separate and not
  duplicated here.

## Consequences

A short lock stall no longer consumes the lease window or loses a heartbeat. A long stall is
bounded to about 12 s per write instead of 45 s and is visible in the executor journal. The
holder of a long write lock on the control side is not changed by this decision.
