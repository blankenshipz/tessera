# ADR 0307: The live check ends on a fenced lease and a twice-confirmed stopped group

## Status

Accepted (executor part). No schema change, no migration, no spec, plan or contract digest
change. Extends [ADR 0257](0257-stopped-route-ends-promptly-fenced-lease-stops-renewing.md)
(a third early exit from the live check's poll loop). Every guardian, custody, budget,
termination and classification rule is unchanged; no fail-closed bound is weakened.

## Context

ADR 0257 lets the poll loop leave before the route window in two cases: a moved route the
guardian or provider stopped, and a route whose desired state is already `stop` with the stop
confirmed. A run whose lease was fenced but whose route neither moved nor recorded `stop` kept
polling. On 2026-12-13 three launches ended 61-115 minutes after launch although their lease
was fenced 99-725 s in and the group had stopped: the route slot and hold stayed taken for that
time, and the late end drew worse labels. The provider may report instances for a few minutes
while a stop spreads; after that nothing changes.

## Decision

1. **A third exit.** After a successful observe and evidence read, the poll loop goes to its
   existing stop tail with `route_ended` `lease_fenced_provider_stopped` when both hold:
   - the session affirmatively reports the route's current lease fenced
     (`SaladLiveSession.lease_fenced`: its own renewal of that lease id and epoch was refused as
     final, `LeaseFenced`, ADR 0257 item 2); and
   - control's observe read the exact group `stopped` with `termination_confirmed` (all four
     instance counts present and zero, no instance listed, no pending change, never on a
     reallocated route) and no output retained, on two consecutive passes.
2. **Fail closed.** A skipped, failed or held pass resets the count; a read with any count
   non-zero, missing or incomplete resets it; a session without the probe, or a probe that
   fails or answers anything but `True`, is never a fence. A running group or unknown counts
   never shorten the run.
3. **Nothing else moves.** Retained output still breaks the loop first. The stop tail, its
   bound (the later of the route window and `STOP_CONFIRM_SECONDS`), the late-exit events wait
   and the classification after the loop are the ADR 0257 ones.

## Consequences

- A fenced run whose group has stopped settles a few minutes after the stop instead of at the
  route window, freeing its route slot and hold.
- The exit needs the live check's own record of the fence. A fence it never saw (its renewal
  never refused) still polls to the route window as before.
- Executor-only change; ships with the next executor deploy. No guardian or control restart.

## Note (ADR 0315, 2026-12-14)

The third exit did not end the 2026-12-14 start-up failures' tails: once the lease is fenced every
heartbeat is refused, so the pass ends at the heartbeat before the stopped-group read, and the
loop leaves through control's cancel before it can count two stopped reads; the stop tail then
waited for the route window. [ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md)
decision 2 adds a fourth exit, in both the poll loop and the stop tail: a run whose runtime
failed before custody (guardian `custody_work_begun: false`, no output, a failed runtime status
line without an entry line or the guardian's non-zero-exit stop) on a group read stopped with all
four counts zero twice in a row ends with `runtime_failed_before_custody_provider_stopped`,
fenced or not. Every fail-closed rule above is kept.
