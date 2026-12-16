# ADR 0329: The live check's stop tail ends on a fenced, stopped group and is bounded

## Status

Accepted. Ships **on**. Narrows the route-window wait of
[ADR 0257](0257-stopped-route-ends-promptly-fenced-lease-stops-renewing.md) for a run that did
not complete; extends [ADR 0307](0307-salad-live-check-ends-on-a-fenced-stopped-group.md) and
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) from the poll loop to
the stop tail; relies on the executor's hold of [ADR 0266](0266-nonzero-exit-ends-live-check.md)
and [ADR 0270](0270-startup-failures-share-a-bounded-pool-with-backoff.md).

No control schema change, no migration, no guardian change, no setting, no image, spec, plan or
contract change. Optional receipt keys only, each absent until used.

## Upgrade, mixed versions and rollback

- **Restart.** Executor only: the live check is the executor's child and reads its own source
  when it starts. Control and the guardian need no restart.
- **Mixed versions.** A live check started before the restart finishes under the earlier rules;
  at the executor's bound it ends on the wind-up signal with no receipt, as it did on SIGKILL.
  An older executor reading a newer receipt ignores the new keys; `stop_tail_bounded` is
  already read since ADR 0270.
- **Rollback.** Restart the previous executor. Nothing stored needs undoing.

## Context

On 2026-12-15 a live check held its route for 23 minutes after control fenced the route's lease
and was then killed before its own bound; it left no receipt. Stack samples showed it was not blocked: it was
in the stop tail, making one bounded provider read per pass and waiting for a stop confirmation
that did not arrive in the form the tail accepts.

The tail of a run that did not complete left only on the guardian's sealed or
provider-confirmed stop, on ADR 0315's "runtime failed before custody" rule, or on ADR 0270's
120 s bound once the guardian reported it stopped the exact group. Otherwise it waited for the
route window (here 80 minutes), and the executor would have killed it 900 s after that.

Control's own observe reading "stopped, all four counts zero" on a fenced lease already ends
the poll loop (ADR 0307). It did not end the tail.

## Decision

1. **Fenced and stopped ends the tail.** In the stop tail of a run that did not complete, when
   control's observe reads the exact group stopped with all four instance counts zero and no
   output retained on `FENCED_STOP_CONFIRMATIONS` (2) consecutive passes, and the session's own
   lease renewal was refused as final (`lease_fenced`, ADR 0307's probe), the tail ends. The
   receipt carries `stop_tail_ended: lease_fenced_provider_stopped`. A failed read, a read that
   is not stopped, unknown counts or a reallocated route reset the count. Retained output and a
   completed run are never cut short. The receipt claims no stop confirmation it did not see.
2. **A fenced driver whose reads are refused does not spin.** When the trusted server refuses
   the tail's observe before any provider call (a closed `SERVER_PRESEND` token on the recorded
   readback, for example `recheck_refused`) on `FENCED_REFUSED_READS` (3) consecutive passes of
   a fenced, not completed run, the tail ends with
   `stop_tail_ended: lease_fenced_reads_refused` and `stop_tail_bounded: true`.

3. **An absolute cap on the tail of a run that did not complete.** `STOP_TAIL_CAP_SECONDS`
   (600) after the tail's first poll the driver leaves, whatever the guardian and control say
   and whether the group reads stopped or not, with `stop_tail_ended: stop_tail_cap` and
   `stop_tail_bounded: true`. A tail that already ends sooner (the route window was reached, or
   ADR 0270's 120 s bound) is unchanged. A completed run's tail keeps its own bounds: it is
   waiting for custody to seal an output that exists.
4. **A hard watchdog inside the live check, so a receipt is always written.** Two timer threads:
   one `STOP_TAIL_CAP_SECONDS + TAIL_HARD_MARGIN_SECONDS` (900 s) after the tail of a run that
   did not complete begins (the margin covers the cancel and stop retries before the poll), one
   `RUN_HARD_GRACE_SECONDS` (840 s) past the route window for any run. A timer that fires
   writes the live receipt as it stands and ends the process. That receipt is never `passed`
   unless the journey already was, claims no confirmation, carries `stop_tail_bounded: true`
   and `hard_stop` (`tail_watchdog`, `run_watchdog` or `executor_windup`), and its reason
   becomes `stop_unresolved` unless a final reason was already recorded. A hard stop sends
   nothing to the provider, control or the guardian. Exactly one of the watchdog and the normal
   path writes the receipt. The hard stop writes the receipt before its log line, and each has
   its own guard: a log line that raises (for example a reentrant stderr write when `SIGUSR1`
   lands while the main thread is writing to stderr) never prevents the receipt or the exit
   with code 2 (v0.150.1 review A-S1). A failed receipt write still exits; the route then
   times out as before.
5. **The executor's own bound preserves the receipt.** At `max_seconds + 900` the executor used
   to send SIGTERM, which the live check defers by design (a restart sends it), and SIGKILL 5 s
   later: no receipt. It now first sends the leader `SIGUSR1`, which the live check answers
   with the same hard stop, waits up to 20 s, then ends whatever is left of the process group
   as before. A receipt left this way is finished like any other receipt; with none the route
   times out as before. The bound itself stays at 900 s: the executor cannot see whether the
   child is in its tail, and the child's own watchdog fires 60 s earlier.

6. **The tail observes a stopped group every 30 s.** One observe is three provider GETs, and
   the tail observed on every pass (5 to 10 s). After `TAIL_STOPPED_READS` (2) consecutive
   fresh observes read the group `stopped`, later passes reuse that state until
   `TAIL_STOPPED_OBSERVE_SECONDS` (30) have passed since it was read. The guardian's status is
   still read on every pass, so its confirmation is seen as promptly as before. A completed
   run slows down only once control has also recorded the termination, because its pass needs
   that record; until then it observes on every pass as before. A failed pass, or a fresh read
   that is not stopped, returns to the pass cadence. A reused state never counts toward the
   consecutive reads of rules 1 and 2 or of ADR 0315; `tail_observes_reused` counts the reuse.

7. **The journal says why.** The live check's stderr is never echoed; the executor took only
   an exception class name from its last line, so the trusted server's "refused before the
   provider call" line read `stderr_unclassified`. The executor now also reduces the live
   check's own fixed-shape lines to closed tokens and logs their counts on one extra line,
   `live check stderr tokens: <token>=<n> ...`:
   - `refused_before_call.<operation>.<detail>`, with the detail one of the four ADR 0235
     server tokens (`recheck_refused`, `credential_recheck`, `guardian_not_ready`,
     `preflight_stale_after_ready`), followed by the recheck's cause when the server names
     one ([ADR 0330](0330-stale-preflight-at-the-use-time-recheck.md));
   - `stop_tail_waiting.<reason>`;
   - `hard_stop.<cause>`;
   - `slow_write_transaction`.
   A field outside its vocabulary, trailing text or any other line counts as
   `stderr_unclassified`. An exception class on the last line is still the class.
8. **The tail says why it waits, once a minute.** One stderr line,
   `live check stop tail waiting: reason=<token> seconds=<n>`, and `stop_tail_wait` on the
   receipt once logged. Reasons: `read_failed`, `late_exit_events`, `custody_seal`,
   `control_stop_unconfirmed` (the guardian stopped the group, control has not confirmed it),
   `guardian_stop_unreported` (control reads stopped with counts zero, the guardian is
   silent), `provider_counts_unconfirmed`, `read_refused_before_call`, `provider_not_stopped`.
   The executor reads the child's stderr when it exits; while a child is still running the
   lines are in its private stderr file in the route's work directory.

9. **A regression test for the handshake question.** The first reading of the stack samples was
   one TLS handshake blocked past the connection deadline. The code does not allow that (socket
   timeout, a watchdog that shuts the socket at the total deadline, the dispatch alarm), and no
   test said so against a real socket. `tests/test_bounded_https_tls_hello.py` now does: a
   loopback listener that accepts and stays silent, and one that trickles handshake bytes so
   every single read succeeds, both end at the total deadline tagged `tls_timeout`. No product
   code changed for this.

## Why no charge is under-counted

- The guardian meters, stops and seals from its own loop and its own provider reads. Nothing
  here changes what it does or when.
- Rule 1 needs control's own recorded termination of the exact group. The executor reads the
  same record and classifies at once, as it already does for ADR 0315.
- Rule 2 confirms nothing. `stop_tail_bounded` makes the executor hold the outcome until it has
  reported the guardian's confirmed stop of the exact group (ADR 0266 item 5, ADR 0270).
- The driver's one stop is sent before the tail's poll and is never resent.
- Rules 3 to 5 confirm nothing either: every such receipt carries `stop_tail_bounded`, so the
  executor holds it the same way. A driver that leaves early sends no heartbeat, exactly like a
  killed one; the guardian's silence, deadline and budget rules stop the group.

## Consequences

- A ten-minute tail on a stopped group makes about 22 observes instead of 60 to 120.
- A fenced route whose group control reads stopped releases its executor slot in two passes
  instead of at the route window.
- A slow provider confirmation on such a route is no longer waited for in the child, so its
  receipt reason is the unresolved-stop one; the executor classifies from control's and the
  guardian's records.

- A run stopped before custody whose provider confirmation takes more than ten minutes is no
  longer classified in the child as a pre-custody reallocation (ADR 0179); the executor
  classifies it from the guardian's record after the hold.
- A live check started by an older executor does not handle `SIGUSR1`: it ends at once with no
  receipt, which is what the SIGKILL did 5 s later.

## Not done here

- The observed route's guardian status was not captured, so which confirmation was missing is
  not known. Rule 1 covers the case where control read the group stopped.
- A completed run whose stop is never confirmed still waits for its route window; only the
  840 s watchdog past the window bounds it.
