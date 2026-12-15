# ADR 0328: The guardian records trouble on output calls; a reported custody failure nothing explains is resubmitted at most twice

## Status

Accepted. Ships **on**. Extends decision 4 of
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) and reuses the lead
window of [ADR 0293](0293-custody-calls-survive-a-slow-guardian.md); the `workload_late`
record and its rule are unchanged.

No control schema change and no migration (schema fingerprint unchanged). Seven new guardian
columns on its own reservations table, added in place when the guardian starts. Two new
optional fields on the recorded guardian final (`output_stall`, `read_failure_lead_seconds`),
absent unless used, so the stored final and its digest are unchanged for every run without
them. One new failure class, `infra_salad_custody_unexplained`. No image, spec, plan or
setting change.

## Upgrade, mixed versions and rollback

- **Restart.** Control first, then the executor, then the guardian. Control before the
  executor is mandatory (see below); the guardian may be restarted at any point.
  A frame that was open across the guardian restart keeps its earlier counts; the new counts
  start at zero for it.
- **Mixed versions.**
  - Older guardian, newer executor and control: the status carries none of the new counts, the
    executor projects nothing, the two evidence branches never fire. The bounded resubmission
    (decision 5) still applies, since it needs no new guardian field.
  - Newer guardian, older executor: the executor copies named status fields only, so the new
    ones are ignored. Nothing changes.
  - Newer executor, older control: the recorded final is a closed shape, so an older control
    refuses a final that carries `output_stall` or `read_failure_lead_seconds` (only a frame
    with a late output answer, a content refusal of an output call, or a recent read failure
    has one). **Control must be upgraded before the executor; this order is mandatory.** No
    version check enforces it: the executor does not learn the control's version before it
    records a final, and none was added here. The failure is closed, not silent: the older
    control refuses the final rather than storing fields it does not know, so no attempt is
    classed or retried on evidence the control cannot read. `docs/recovery.md` carries the
    order in the upgrade steps.
- **Rollback.** Restart the previous versions. The guardian columns stay and are ignored.
  An attempt already classed `infra_salad_custody_unexplained` is an unknown class to an older
  control's reports; let such a stage finish, or roll back control only once none is open.

## Context

A run claimed its work, then reported `custody` to the guardian (`workload_failed:custody`, no
exit code, nothing kept) and was classed `salad_not_passed`, permanent. The same image and
spec had passed minutes earlier. `custody` is never produced by the stage's own code. ADR 0315
decision 4 found none of its guardian-side records, because the guardian recorded nothing when
it answered an output call too late for the runtime's 10 s client timeout: the late record of
ADR 0293 covers begin-once and the legacy retain only, and a reply cut off on an output call
counted only in the general connection count. Separately, any later refusal cleared
`last_refusal_read_failure`, so a real read failure followed by an unrelated refusal left no
evidence either.

## Decision

1. **Output-call record.** For `/v1/workload/outputs` and `/v1/workload/output-chunk`, once
   the call's binding matched the frame and its token was verified by the output charge, the
   guardian counts per frame:
   - `output_late`: the call was answered (served or refused) more than
     `WORKLOAD_CLIENT_TIMEOUT_SECONDS` (10 s) after the service began handling it. The clock
     is the guardian's own and starts after the request body is read, so it covers the
     guardian's provider read and nothing the sender controls. **This elapsed-time rule
     cannot fire with the present budgets** (see "What the output record does not cover"); it
     is kept as a closed record should a budget change. It also counts the two ADR 0293 conditions
     for these paths: the first request of a drain that began after the listener was left
     unattended past the client timeout, and a refusal on a stale platform heartbeat. One call
     counts once.
   - `output_cut_off`: the reply to a call counted late could not be written. A fast answer
     the client hung up on counts in neither.
   - `output_content_refused`: an output call refused for its own content (closed codes:
     wrong digest, size, name, range, conflict, cap, chunk budget).
   The time of the last late or cut-off answer is kept only while no stop is recorded for the
   frame, so uploads that continue after a failure report cannot move it. The first stop is
   the earliest of a non-zero exit seen, a stop requested, and the accepted failure report
   (`workload_failed_at`, new, since a report writes no `stop_requested` record).
2. **Read-failure time.** The guardian keeps when it last refused a call on a failed provider
   read and when it last refused a call for its content (the codes above, and
   `operation_consumed`). Its status gives `read_failure_lead_seconds` (last read failure to
   first stop) only when no content refusal followed that read failure.
3. **Final.** The executor projects `output_stall` (`late`, `cut_off`, `content_refused`, and
   `lead_seconds` when a stop followed) when any of the three counts is at least 1, so a
   content refusal reaches control on its own, with no late or cut-off answer, and
   `read_failure_lead_seconds` beside `workload_read_failures`. Both are closed shapes.
4. **Classification (`_reported_custody_failure`).** Two additions; every earlier veto stays
   (an exit code, kept output on the final or the receipt, a status line naming the entry):
   - `output_stall`, for reason `custody` only: `late` or `cut_off` at least 1, `lead_seconds`
     from 0 to 360, and `content_refused` exactly 0. Never for `input` or `input_fetch`.
   - `read` is also accepted on `read_failure_lead_seconds` from 0 to 360, whatever refusal
     came later; `last_refusal_read_failure` keeps working as before.
5. **Bounded resubmission.** A not-passed attempt whose recorded guardian final has first stop
   cause exactly `workload_failed:custody`, with no exit code, no manifest, artifact or output
   kept, no entry status line and no content refusal, and which decision 4 did not explain,
   ends `failed_transient` / `infra_salad_custody_unexplained` instead of permanent, when all
   of these hold:
   - fewer than two of the stage's other attempts already ended in that class;
   - an infrastructure retry is left in `retry.infra_retries` and an attempt number is left;
   - the campaign's held plus settled cents plus one more whole hold of the stage fit the
     budget cap.
   Otherwise it stays `salad_not_passed`, and a `campaign.salad_stop_retry_refused` event
   names rule `custody_unexplained` and the closed code. The conditions are read again in the
   transaction that writes the attempt. The count is the stage's own attempt rows, so it
   survives restarts and needs no new column. `workload_failed:entry`, `entry_timeout`,
   `output`, `manifest`, `install`, `input` and `input_fetch` never qualify.

## What the output record does not cover

The run that prompted this ADR most likely failed because the runtime's 10 s client timeout
expired while the guardian was busy. The output record of decision 1 does **not** detect that
shape, and no threshold on the measured interval could:

- The interval starts after the body is read. For the output-plan call the whole request has a
  hard alarm 10 s after accept (`REQUEST_SECONDS`), so the interval is always under 10 s. For a
  chunk call the work after the body is budgeted at 5 s (`POST_BODY_WORK_SECONDS`): the
  provider read has a 2 s transport deadline inside a 4.5 s budget, so a slow read becomes a
  counted read failure (decision 2), not a late answer. Only local work stalling for more than
  10 s inside a chunk call's 20 s alarm could exceed the threshold.
- Lowering the threshold would make the rule fire, but an answer given 3 or 5 s after the body
  did not cause a 10 s client timeout, so it would be evidence of nothing. The threshold stays
  at the client timeout.
- The time a client really loses is spent before the guardian accepts the connection (the
  single thread is on its loop pass or on another request). The guardian's clock does not see
  that wait, and a connection whose client gave up is unauthenticated, so it cannot be tied
  to a frame. The unattended-listener condition does not close the gap: the abandoned
  connection is the first request of the drain, and the live retry behind it has an unknown
  wait and is not counted.
- `output_cut_off` needs a call counted late, so it does not fire for this shape either.

What does fire: a refusal on a stale platform heartbeat, the first live request of a drain
after an unattended stretch, and a failed provider read (decision 2, which also covers a read
that was merely slow, since the read deadline turns it into a failure). A runtime that timed
out against a busy guardian with none of these is covered **only by decision 5**: at most two
resubmissions per stage, each a whole hold. That fails closed and is the intended bound, but it
is a bounded guess, not evidence. A measure of the wait before accept that a sender cannot
inflate is not part of this change.

## Why this mechanism for decision 5

It is the same seam as the two existing not-passed retry rules (ADR 0278 and the v0.149.0
control-fence rule): one more closed refusal function, one more class in
`PLACEMENT_RETRY_CLASSES`. Because the class starts with `infra_`, every existing count already
sees it: `infra_attempts`, the worst-case formula `max_attempts + infra_retries +
max_class_fallbacks`, the attempt-number cap, and the reservation of the next attempt's whole
hold under the campaign, project and provider limits. Settlement is untouched: the attempt
settles exactly as the `salad_not_passed` attempt it was (its whole bounded hold on a clean
final). A separate retry pool or a stored counter would need a schema step and new accounting
for no gain.

## Safety argument

- The runtime's text never selects a class. Decision 4 needs the guardian's own clock to show
  a late answer; a workload cannot make the guardian's provider read slow, cannot make the
  loop leave its listener, and gains nothing by sending slowly or hanging up early.
- A workload that wants a retry can still report `custody` falsely. Under decision 5 it gets
  at most two more attempts of that stage, each charged its whole hold, each inside the
  approved worst case and the budget cap, and never with an output accepted. Before this ADR
  the same forged report cost one hold and ended the stage; the added exposure is bounded and
  was already approved as infrastructure retries.
- **Accepted risk: the report is self-made.** Any process in the container holds the frame's
  token and can post `reason=custody`. With no guardian-side evidence it now receives up to
  two resubmissions that are not scientific retries. Each is charged its whole hold, keeps no
  output, counts against `retry.infra_retries`, the attempt numbers and the budget cap, and
  holdout stages are excluded from the rule. The exposure is accepted at that bound.
- A resubmission still runs after a sibling stage has failed the campaign, as for the other
  `infra_` classes.
- Known limits: a malformed output call is refused `workload_rejected`, which the guardian
  cannot tell from a state refusal, so it is not counted as a content refusal. The unattended
  listener condition can be met by any output call that happens to be first in such a drain;
  the stretch itself is the guardian's doing. The budget check at classification reads the
  campaign cap only; project and provider limits are enforced when the next hold is reserved,
  where a refusal ends the stage without a new charge.

## Tests

`tests/test_salad_output_call_evidence.py` (guardian record, projection, classification
vetoes, read-failure survival, a content refusal with no late answer, a read failure after
the stop, the real handler over a local socket for cut-off output replies) and `tests/test_salad_custody_resubmission.py` (first
occurrence end to end, count of two, restart, other stage, infra bound, attempt numbers,
budget, excluded reasons, exit code, content refusal with and without a late answer, kept
output).

## Not done

- A guardian-side measure of the wait before accept (see "What the output record does not
  cover"), and a version check between executor and control.

- The closed `guardian_final_evidence` block in the campaign receipt (the diagnosis note's
  item 3) is not part of this change.
- The existing `late` branch of ADR 0315 reads `workload_late_lead_seconds`, which is measured
  to a non-zero exit or a requested stop and so is absent for a reported failure. Left as it
  is here.
