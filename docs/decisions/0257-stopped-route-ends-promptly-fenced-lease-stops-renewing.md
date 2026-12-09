# ADR 0257: A moved or stopped Salad route ends promptly; a fenced lease stops renewing

## Status

Accepted. No schema change. Amends [ADR 0149](0149-salad-provider-confirmed-termination.md)
(when the live check leaves its poll loop), [ADR 0179](0179-precustody-reallocation-retry.md)
(the reallocated run reaches its existing classification sooner) and
[ADR 0075](0075-executor-worker-credential-cancels-own-route.md) (what renewers do after the
route's own stop fences its grant). Every guardian, custody, budget and termination rule is
unchanged; no fail-closed bound is weakened.

## Context

Two hour-budget Salad runs (workload 3600 s, route window 6900 s) ended about 3300 s after
their route started, about 3090 s after the provider first reported them running.

- In the first, the provider moved the instance (a different allocation, read as
  `reallocation_uncertain`, so control set `reallocated`). The executor's worker credential
  recorded a stop, which fenced the grant (epoch bumped) as ADR 0075 intends, and the provider
  confirmed the group stopped seconds later. The live check child then kept polling for the
  rest of the route window (about an hour): its poll loop ended only on an allocation timeout,
  a workload failure, a start failure or retained output. The attempt stayed `running` with a
  fenced grant and a lapsed lease, held its route slot and hold, and the executor logged a
  refused running-lease renewal every 10 s for that hour.
- In the second, the container stopped on its own, output was retained, and the outcome was
  recorded as usual; the few refused renewals after its own stop were harmless noise.

The first suspicion was that the execution lease could not be renewed past some cap.

## Findings

- **The lease is not the cause.** A Salad lease's hard expiry is
  `min(grant expiry, credential expiry, issue + declared duration + provisioning allowance)`
  (3600 + 1500 s here). Renewed every 10 s by a healthy executor, it renews for more than
  70 minutes and is refused only past its hard expiry
  (`tests/test_salad_route_ended_promptly.py`). The refusals in the incident followed the
  grant's fence by the route's own stop, not a lease bound.
- **No Tessera cap ends a 3600 s segment near 3300 s.** The earliest cap is the runtime's
  SIGTERM of the entry at its soft deadline, the segment budget less 20 s counted from the
  runtime's start (about 3580 s); the entry is told both deadlines
  (`TESSERA_ENTRY_SOFT_DEADLINE_SECONDS`, `TESSERA_ENTRY_HARD_DEADLINE_SECONDS`). The guardian
  ends the billed running window at first running + workload + 120 s upload grace (3720 s);
  the lease hard expiry is issue + 5100 s. All are sized from the segment budget plus upload
  time and lie at least about eight minutes past where both runs ended
  (`tests/test_salad_segment_caps.py`). Both runs ended from the provider or container side.
  A segment that must checkpoint and write metrics needs to plan to the soft deadline it is
  given, not to the declared `workload_seconds`; that is workload code, not a platform cap.

## Decision

1. **The poll loop leaves as soon as nothing can produce output.** After a successful
   observe and evidence read, the live check goes straight to its existing stop tail
   (`route_ended` on the receipt) when:
   - the route was moved (control's `reallocated` fence or the guardian's `allocation_changed`
     stop) and the guardian stopped it for that or the provider confirmed the exact group
     stopped (`reallocated_stopped`); or
   - control already records the desired state `stop` (anyone's stop) and the provider
     confirmed termination (`stop_requested_provider_stopped`).

   Only affirmative facts count; a failed, partial or unknown read never ends the run.
   Retained output is never cut short: the loop still breaks on it first and a completed run
   still waits `CUSTODY_SEAL_SECONDS` for custody to seal. An ended route's tail leaves on the
   first provider-confirmed stop; it keeps the route-window path's bound (the later of the
   route window and `STOP_CONFIRM_SECONDS` from the tail's start), so a provider confirmation
   that takes minutes is classified exactly as before. The classification after the loop is the
   existing one: `provider_reallocated_before_custody` (an infrastructure retry when no custody
   work began, ADR 0179), otherwise custody unsealed or interrupted. A moved route's output is
   never imported and nothing is restarted or deleted through it.
2. **A fenced lease stops renewing.** A final renewal refusal (grant not active or expired,
   epoch or lease no longer current, launch error reported, authority expiring) is raised as
   `LeaseFenced`, a subclass of `Conflict` that keeps the `Conflict` name in every recorded
   error class and closed allowlist. A disconnected or not-ready worker still raises a plain
   `Conflict` and is retried. The executor's running-lease renewal and the keepalive stop
   renewing such a lease and note `running_lease_fenced` once per attempt; the live check's
   own keepalive stops sending renewals for it. Nothing fences or kills the child and the
   finish path is unchanged. A fenced own lease is not counted as a refused renewal, a
   heartbeat give-up or a lease lapse in the keepalive counts. Transient failures (lock,
   timeout) are retried every pass as before.
3. **Late exits are named without a new read.** The guardian already makes its one claimed
   post-stop system-events read after any stop not caused by retained output (within the daily
   watch budget and the 429 rule). An ended route's stop tail waits up to 60 s, inside the stop
   bound, for that read to be recorded, and the receipt says `late_exit_events` `recorded` (a
   read or empty result), the read's own `unavailable` or `log_quota_exhausted` outcome, or
   `not_recorded`, so an `Instance Exited: <code>` can be told from a node move.

## Consequences

- A moved or stopped run settles within a few minutes of the provider-confirmed stop instead
  of at the route window, freeing its route slot and hold sooner.
- The executor journal no longer repeats a refused renewal every 10 s for a fenced lease.
- Not changed: the exit watch still reads system events only in its first window after start;
  a late exit is named only through the post-stop read.
