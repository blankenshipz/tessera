# ADR 0266: A container that exited non-zero ends the Salad live check promptly

## Status

Accepted. No schema change and no migration. Amends
[ADR 0257](0257-stopped-route-ends-promptly-fenced-lease-stops-renewing.md) (early end of the live check's poll loop and its
stop-tail bound) for one more affirmative guardian fact. Classification, retry semantics,
settlement, budgets, leases, fences, custody and executor pinning are unchanged: the attempt
resolves through the existing `salad_container_exited_nonzero` / no-manifest handling (ADR
0262, 0263, 0264), which reads the guardian's own record, not the live receipt's words.

## Context

On 5 December 2026 a Salad GPU attempt's container exited with code 1 on one machine. The
guardian's exit watch recorded stop cause `container_exited_nonzero` at 16:39:43Z, put the frame
into stop-only recovery, and stopped and sealed the group at 16:39:52Z (`exact_terminal`, no
output, empty container log). Control recorded the live check's own worker cancel 0.2 s after
the stop cause. The live-check child then kept polling for more than an hour toward its route
window (about 2 h 10 min), so the attempt stayed `running`/`executing` with its hold, no failure
class and no terminal-attempts feed line, and could not be reconciled (ADR 0216 needs
`unknown`).

Reading the driver (`salad_live_check._drive`) and reproducing the timeline on fakes shows two
gaps:

1. **Poll loop.** The loop ends early only on `allocation_timeout`, a `workload_failed:` cause,
   `start_failure_suspected`, retained output, or `_route_ended` (a moved route, or a control
   stop plus a provider-confirmed termination). `container_exited_nonzero` is none of these. In
   the incident the loop was left by accident: the guardian refuses heartbeats with
   `stop_only` once a frame is in recovery, the refusal is not held, and the driver went to its
   exact-stop tail. That is why control saw the driver's cancel within a fraction of a second.
   With a heartbeat that is still accepted, the loop polls to the route window.
2. **Stop tail (what actually hung).** The tail waits for `stop_confirmed` (the guardian's
   sealed stop *and* control's own observe confirming termination of the exact group) or
   `provider_stop_confirmed` (that, or a guardian `reconciled` status), bounded by
   `max(route deadline, now + STOP_CONFIRM_SECONDS)`. Mid-run, that bound is the route window.
   The guardian seals on its own provider read (`state == "stopped"`), while control confirms
   termination only on stricter evidence (all instance counts zero and present, no instances,
   no pending change). When control's observe never confirms, neither flag ever becomes true
   and the tail polls to the window, writing an observation each pass (the incident's only
   stderr lines were `slow_write_transaction`).

## Decision

1. `_route_ended` returns the new closed token `container_exited_nonzero`
   (`ROUTE_ENDED_EXITED_NONZERO`) when a successful evidence read names the guardian's stop
   cause `container_exited_nonzero` and no output is retained. Only that affirmative, closed
   cause counts. A failed read is skipped as before, and a partial read (no stop cause) or an
   unrecognised cause (`invalid_code`) never ends the run. Retained output is checked first
   and still completes the run, waiting for custody to seal.
2. When the poll loop ends on that token, the receipt's `reason` is `container_exited_nonzero`,
   now one of `GUARDIAN_REASONS`. The guardian's own stop decides it, so later steps never
   overwrite it and the cancel's `cancel_cause.class` is `guardian_stop_cause`. The receipt
   also carries `route_ended: container_exited_nonzero`.
3. In the stop tail, once an evidence read names `container_exited_nonzero` with no output
   retained on a run that did not complete, and the same read's guardian status says the
   guardian itself stopped the exact group (`stopped` with `exact_terminal_and_sealed`, not an
   orphan and no uncertain allocation, or `reconciled` with
   `provider_confirmed_exact_group_stopped`; the evidence field `guardian_group_stopped`),
   confirmation is awaited for at most `STOP_CONFIRM_SECONDS` (120 s) from the start of the
   tail, not to the route window. The cause alone is not enough: while the guardian has not
   stopped the group (its own provider stop failing, say), the tail keeps the existing longer
   bound. `guardian_group_stopped` never counts as `stop_confirmed` or permits acceptance; it
   only chooses the bound. The tail still leaves on the first confirmation. This also covers the incident's path, where the
   loop was left through the `stop_only` heartbeat refusal before the stop cause was read. On
   any tail read that names the cause, checked before the confirmation breaks, a reason that
   is not already final (and is not `cancel_unrecorded`) becomes `container_exited_nonzero`. The cancel class stays what the driver actually sent
   (`guardian_refusal` on that path).
4. Nothing else changes. One exact cancel and one exact stop are sent as before. The receipt
   stays non-passing (`inconclusive`). The executor classifies the attempt from the guardian's
   recorded final and system events: exit code 1 on one machine with an empty tail is
   `salad_container_exited_nonzero`, permanent, unless the ADR 0264 move-evidence rule applies.
   The 137/143 `PLATFORM_EXIT_CODES` handling in `salad_exit_watch` and
   `campaign_provider_salad` is untouched. The guardian keeps its own stop, seal and
   settlement authority.
5. **A final reason never hides an unconfirmed stop.** The receipt's `reason` says why the run
   ended; `stop_confirmed` and `provider_stop_confirmed` say whether its exact stop was
   confirmed. The executor's `STOP_PENDING_FINAL_REASONS` (`container_exited_nonzero`) gets the
   same group-stop hold as `STOP_UNRESOLVED_REASONS` whenever the receipt is not passed and
   neither flag is true (and control has not confirmed termination, and the route has a created
   group). Before the outcome is recorded, the executor reads the guardian's status for the
   exact group control recorded and, only when it says `stopped` (exact terminal, custody
   sealed) or provider-`reconciled`, sends `report_group_stopped`, which control records as
   `provider_group_stopped` termination evidence (ADR 0160). Until then the finish is deferred,
   bounded as any deferred finish. So the driver leaves at 120 s only once the guardian says
   it stopped the exact group, and the executor still re-reads the guardian's status for the
   exact group control recorded and reports it to control, as it did before this ADR when the
   same incident fell through to `custody_stop_or_reconnect_unresolved`. A receipt whose stop was confirmed is not held.

## Consequences

- An early-crashing container ends its live check within about two minutes of the guardian's
  stop instead of at the route window. When control has not confirmed the stop, the executor
  holds the outcome until the guardian confirms the exact group stopped and reports that to
  control as `provider_group_stopped` termination evidence, then records the outcome (bounded
  by the deferred-finish limits; a guardian that never confirms holds and reports nothing until
  that bound). The attempt then gets its failure class (`salad_container_exited_nonzero` for
  exit 1 on one machine), its no-manifest signal and its terminal-attempts feed line.
- The stop tail's sleep is bounded by the same deadline as its exit check, so it never runs
  past the 120 s bound by a poll interval.
- A completed run (retained output) is unaffected and still waits for custody to seal.
- Not addressed: why control's observe did not confirm termination of a group the guardian had
  sealed as exactly terminal. Its stricter terminal test (instance counts present and zero, no
  listed instances, no pending change) is the likely difference. It is left as is; this ADR
  only stops the driver from waiting on it to the route window for an exited container.

## Tests

`tests/test_salad_route_ended_promptly.py` (section 2b) reproduces the incident on a fake clock:

- the poll loop ends early on `container_exited_nonzero` with no retained output, with
  `route_ended`, `reason` and `cancel_cause.class` the expected closed tokens and one stop;
- with a `stop_only` heartbeat refusal and no control confirmation, the run ends at the stop
  bound, not the window, once the guardian's status says it stopped the exact group;
- with the cause read but the guardian never stopping the group, the tail keeps the longer
  bound (the route window);
- partial, unknown and failed reads never end the run;
- retained output still completes as a verified pass;
- with the rule disabled, the same run polls to the window.

`tests/test_salad_exited_nonzero_group_stop_hold.py` takes the incident receipt to the executor:
with the guardian's status first `armed` then `stopped` for the exact group and control
unconfirmed, the finish is deferred, `report_group_stopped` is sent once before the outcome
(control's `provider_group_stopped` evidence), one no-manifest outcome is recorded with the
signal `container_exited_nonzero`, and the guardian final classifies as
`salad_container_exited_nonzero`. A guardian that never confirms holds with no report and no
outcome; a receipt whose stop was confirmed is not held. Control's acceptance of
`report_group_stopped` and the budget hold's settlement after the outcome are not exercised
there (the executor runs against a fake control); they are the existing paths covered by
`tests/test_termination_evidence_reconcile.py` and are unchanged.

## Note (ADR 0315 and ADR 0329, 2026-12-14)

Two later decision items shorten waits described above. Neither item changes how the executor
classifies or settles the attempt. (ADR 0315 decision 1 separately reclassifies an identity timeout
before custody.)

- [ADR 0329](0329-live-check-stop-tail-bounds.md) decision 3: the "longer bound" of decision 3
  above is no longer the route window. While the guardian has not stopped the group, the tail of a run
  that did not complete leaves `STOP_TAIL_CAP_SECONDS` (600 s) after its first poll with
  `stop_tail_ended: stop_tail_cap` and `stop_tail_bounded: true`, and the executor holds the
  outcome for the guardian's confirmed stop of the exact group.
- [ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) decision 2: with this
  ADR's rule disabled, a non-zero exit before custody still ends the poll loop once control reads
  the exact group stopped with all four counts zero twice in a row
  (`runtime_failed_before_custody_provider_stopped`). For a group control confirms
  stopped, the run in the test polls to the window only with both rules disabled.
