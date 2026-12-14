# ADR 0310: The runner's review pre-approval lookups read without the write lock

## Status

Accepted. No schema change, no migration, no spec, plan or contract digest change. Control
restart only. No approval, delegation or review semantics change.

## Context

`CampaignStore.runner_connection()` always begins `IMMEDIATE`, so every runner block holds the
database write lock for its whole body, even when it only reads. The Salad driver's review
pre-approval lookups (ADR 0044, ADR 0150) were such blocks: `_preapproval` (the stage's
pre-approval and the delegation bound to the approval, whose lookup scans the project's
`events` by JSON payload), the delegation id read at the top of `_delegated_preapproval`, and
the `evaluate` reads of `_delegate_source` and `_delegate_reviews`. On a host under memory
pressure these bodies took tens of seconds with no rows changed, and ran on every pass. A
concurrent writer (an executor's heartbeat or lease renewal, a command) waited out its own
busy timeout and failed with "database is locked", which in one case refused a create.

## Decision

1. **A read helper.** `CampaignStore.runner_read()` opens one connection with
   `PRAGMA query_only = ON` and a deferred `BEGIN`, checks the restore hold exactly as
   `runner_connection()` does (refusing with the same `Forbidden`), yields, and always rolls
   back. A deferred transaction takes only a shared lock for its reads, so a writer can take
   the write lock at any time; with the WAL a reader never blocks a writer's commit, and in
   rollback-journal mode the commit waits for the snapshot within `busy_timeout`. A write
   through it fails rather than upgrading the lock. A slow read is logged as `runner_read`
   with the same timing split as ADR 0267.
2. **The four lookups use it.** `_preapproval`, the delegation id read of
   `_delegated_preapproval`, and the read blocks of `_delegate_source` and `_delegate_reviews`.
   The write that records a delegated pre-approval (`record_delegated_preapproval` and its
   event) stays in `runner_connection()`.
3. **A stale read decides no write on its own.** Each of these values was already read in a
   transaction separate from the write it informs, so nothing that was atomic becomes
   non-atomic. The decisions that follow re-check under their own write lock:
   `record_delegated_preapproval` re-reads the campaign, approval and delegation; the
   `assess_source` and `resolve_decision` steps carry the `expected_revision` that was read
   and are authorized by `authorize_delegated`, which re-evaluates the pre-approval inside the
   step's write transaction. A stale "no pre-approval" only leaves a review with a person for
   one more pass, as before.

## Consequences

The runner no longer refuses concurrent writers during these lookups. Other read-only runner
blocks (for example the review carry-over reads) still use `runner_connection()` and can move
to `runner_read()` the same way. `tests/test_campaign_salad_preapproval_lock.py` takes the
write lock from a second connection with no wait inside each lookup, and checks that a write
through `runner_read()` is refused.
