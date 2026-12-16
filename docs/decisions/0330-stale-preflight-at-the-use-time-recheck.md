# ADR 0330: A preflight aged by slow control writes is re-read once at the use-time recheck

## Status

Accepted. Ships **on**. Amends the use-time recheck of
[ADR 0235](0235-presend-failure-classes.md) and
[ADR 0205](0205-salad-precreate-auto-release.md); the freshness bound itself (5 s) and every
other claim check are unchanged.

No control schema change, no migration, no guardian change, no setting, no reply-shape or
digest change. One optional suffix on an existing log line.

## Upgrade, mixed versions and rollback

- **Restart.** Executor only: the trusted server runs inside the executor's live check child.
- **Mixed versions.** Control and the guardian see the same calls as before, with at most one
  extra preflight read in front of a create, start or stop. An older executor journal reader
  sees the suffixed log line as `stderr_unclassified`, as it saw the unsuffixed one.
- **Rollback.** Restart the previous executor. Nothing stored needs undoing.

## Context

On 2026-12-15, 21 s after a route was launched just after a deploy restart, with three to four
routes starting, its create was refused before any provider call. The receipt carries
`create_refused_before_call: recheck_refused`: the second claim check in
`TrustedSaladServer.request`, the recheck that immediately follows the claim, raised.

That recheck runs every check of the claim again. Between the claim and it, microseconds
apart in a healthy process, almost nothing can change. One check depends on time alone:

- the preflight must be at most `PREFLIGHT_MAX_AGE_SECONDS` (5 s) old, counted from its
  earliest read (`preflight_refusal`, raised as "Fresh exact Salad target preflight required").

The dispatcher requires the preflight to be under 3 s old before it writes the intent. After
that come the intent write and the claim write, two control write transactions. The budget
table allows 0.5 s for them. The same night's live check stderr shows control writes of this
process class holding 0.25 to 0.86 s as a rule and 4.0, 4.5 and 4.6 s at worst
(`slow_write_transaction`). One such write between the preflight and the recheck puts the
preflight past 5 s.

The second attempt's stderr shows the mechanism directly, on a read: a `read_instance` was
refused with `recheck_refused`, `error_type=Conflict`, on the line straight after a 4.47 s
write. For an observe the claim checks no lease, budget or capability, and the route, package
and claim cannot change in that gap; the preflight age is the only check that can turn.

**What is proven and what is not.** The read's cause is established by elimination from the
code and that stderr. The create's is inferred from the same mechanism in the same conditions:
its own stderr was not captured, and a create's recheck also re-checks the lease and epoch,
the budget hook, the desired state and the capability policy, which this evidence cannot rule
out. The journal shows no fence for that attempt before the refusal. The refusal line now
carries the cause (decision 3), so the next occurrence is decided by the journal.

## Decision

1. **Re-read once, then recheck.** When the first use-time recheck of a claimed create, start
   or stop raises `Conflict` and the preflight it was given is older than its use-time bound,
   the server reads the preflight again once (the same bounded reads as the dispatcher's, no
   effect) and runs the recheck again with the fresh preflight. Every check runs again in full
   against current state. Success continues exactly as before: credential check, `ready`,
   the existing post-`ready` re-read, the second recheck, one provider call.
2. **Everything else still refuses before any provider call**, as `recheck_refused`: a refusal
   with a fresh preflight, a failed re-read, a recheck that refuses the fresh preflight too.
   At most one re-read is made per request at this step. The claim is the same committed one;
   no claim, intent or effect is created, reset or retried, so a second POST is impossible.
3. **The refusal names its cause.** The server's line gains a closed suffix when a recheck
   refused: `cause=preflight_stale`, `cause=claim_conflict` or
   `cause=claim_conflict_after_reread`. The executor journal token becomes
   `refused_before_call.<operation>.recheck_refused.<cause>` (ADR 0329).
4. **The post-`ready` recheck of a create or start is unchanged.** The guardian counts
   `DISPATCH_RECHECK_SECONDS` (6 s) from its `ready` admission to the create POST in its
   lost-create margin, and ADR 0235's re-read after `ready` already uses that allowance. A
   second read there would not fit it, so a stale preflight at that step still refuses.
5. **A stop is re-read at both rechecks.** No `ready` precedes a stop, and the guardian cancel
   in front of its second recheck can take seconds. A stop refused there was never sent again
   (the stop effect exists), leaving the stop to the guardian alone.
6. **Reads and deletes are not re-read.** A refused observe costs one pass; the next pass
   reads again.

## Why this is safe

- The use-time bound exists so that a create acts on a current view of the provider (group
  absent, capacity, quota). A re-read gives a newer view than the one that expired.
- Authority is not widened: the recheck that follows the re-read is the full claim check
  inside control's transaction, and the credential check and the guardian's `ready` follow it.
- The re-read happens before `ready`, so no guardian clock is running for it.
- Cost: at most one extra preflight (four provider GETs for a create or start, one for a
  stop), only when a recheck was refused with a stale preflight.

## Not done here

- The slow control writes themselves (up to 4.6 s just after the restart) are the underlying
  condition and are not addressed.
- The intent-age rule (3 s) and the budget table's 0.5 s allowance for the intent and claim
  writes are unchanged; a write slower than that is now absorbed by the re-read, not budgeted.
- A stale preflight at the post-`ready` recheck of a create or start (decision 4).
