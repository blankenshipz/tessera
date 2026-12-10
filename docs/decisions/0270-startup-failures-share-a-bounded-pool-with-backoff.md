# ADR 0270: Startup failures share one bounded pool, back off, and settle promptly

## Status

Accepted for build and review; not deployed. No schema change (still schema 96) and no
migration. Amends [ADR 0179](0179-precustody-reallocation-retry.md) (the pre-custody
reallocation bound becomes one pool with the new startup retries), widens
[ADR 0266](0266-nonzero-exit-ends-live-check.md) items 3 and 5 (the short stop-tail bound and the
executor's hold now cover every stop cause), and reuses the recorded-facts reader of
[ADR 0281](0281-agents-operate-their-own-campaigns.md) (exit-1 rule). No money, custody,
guardian-termination, lease-fence, sealed-scorer or self-approval invariant is weakened.

Numbering: 0267 belongs to a separate branch; 0281 (written as 0268) and 0269 are on the
branch this one stacks on. If anything else lands first with 0270, this record may need
renumbering.

## Context

In the second round of runs on 6 December 2026 every chain failure and three hangs of about two
hours were startup failures: the allocation changed at route, the input fetch failed, custody
never began, or the container exited with code 1 about 4.5 minutes after the route started with
an empty log or the same short output each time, on unrelated stage types. Retries were
immediate: one stage spent all three of its attempts in 21 minutes during a burst that hit
several seeds at once. A hang was the same crash seen late: the lease was fenced a few minutes
after route start, and the outcome only arrived at the route window.

Three gaps in the code:

1. A pre-custody reallocation had its own bound (`max_reallocation_retries`, default 2), so a
   burst of three moves failed the stage, and the next attempt was placed at once.
2. An exit-1 crash with empty or already-seen output was a permanent stage failure for every
   campaign. Only an agent could rerun one, and only as a new campaign (ADR 0281).
3. The live check's stop tail waited for control's own termination confirmation up to the route
   window for every stop cause except `container_exited_nonzero` (ADR 0266), even when the
   guardian had already stopped and sealed the exact group.

## Decision

1. **One startup pool per stage.** New optional `retry.startup_retries` (0 to 3, default 0,
   omitted from the serialized spec at 0 so every earlier digest holds). A stage's startup pool
   is `max_reallocation_retries + startup_retries` (`RetryPolicy.startup_pool`). Both kinds of
   startup failure below spend it; when it is spent, the next one fails the stage as before
   (`provider_reallocated_before_custody_exhausted`, or the crash's own permanent class).
   Exit-1 retries are further limited to `startup_retries` alone (`exit1_room`): reallocation
   retries are left out of the experiment-ceiling check because a move before custody costs
   little or nothing, so they are never spent on a crash that ran and may have been billed. A
   stored spec (`startup_retries` 0) therefore never takes an exit-1 retry.
2. **Exposure counts the pool.** `startup_retries` is in `worst_case_attempts` (the experiment
   ceiling check) and so in `hold_attempts` (the task budget and every per-task profile
   ceiling); the reallocation part already was. So every startup attempt is inside the hold
   count the approver saw, and every billed exit-1 retry is inside the `worst_case_attempts`
   the experiment ceiling was checked over. The approval summary (`infra_retry_policy`) names
   `startup_retries` when a stage has it, next to `worst_case_attempts`. Each attempt still has its own grant, hold, receipt and settlement,
   and the campaign cap, the open-exposure rule and the attempt-number cap (5 per stage, a
   database CHECK) still bind.
3. **Salad submit default.** A freshly submitted stage that may run on Salad and leaves
   `startup_retries` unset gets `SALAD_DEFAULT_STARTUP_RETRIES` (2) written into its spec before
   the digest, exactly like the ADR 0215 `infra_retries` default: an explicit value (0 included)
   is kept, a stored spec or a rerun derived from one is never defaulted, and the default is
   skipped wherever the stage would not validate or would exceed the experiment ceiling or a
   named operator profile's (or its fallback chain's) per-task ceiling. Each default is tried on
   its own, so one that does not fit never removes the other. Because the default is written
   into the spec, a new Salad submit that leaves the field unset now has a different digest
   from the same raw spec before this change: a pinned arm digest worked out earlier
   (`expected_spec_digest` on submit, standing-approval creation or submission approval) is
   refused with "Spec digest does not match" and must be recomputed. This fails closed; stored
   specs and existing approvals keep their digests.
4. **Startup exit 1, run by the runner.** When a stage's latest attempt failed permanently as
   a container exit (`salad_container_exited_nonzero`) with exit code exactly 1, the runner
   first applies the strict alternate-profile rule (ADR 0169) exactly as before: a stage with
   alternate profiles whose run ended unstable or with a provider-confirmed termination is held
   (`post_start_switch_refused`) for a person's `failed_stages` rerun, and no startup retry is
   considered. Only when that hold does not apply does the runner read the recorded facts with
   the agents' reader (`agent_campaign_ops.exit1_facts`) and apply the same predicate
   (`retry_exit1_identical`): guardian stop confirmed, the attempt's exposure settled, and a
   container-log digest that is empty or identical to an earlier exit-1 crash in the same
   organisation. "Earlier" means a crash whose row was last written before this attempt was
   created (so it surely ended before this attempt began) and that is not one of this
   campaign's other stages; crashes running at the same time in sibling stages, arms or
   campaigns never vouch for each other, so the same new output in all of them fails all of
   them. This narrows the agents' rerun rule the same way. Only digests are read, never log
   text. If the facts hold, the exit-1 part of the pool has room and the backoff has passed,
   the runner records one `campaign.startup_retry` event (match: the attempt id; class
   `startup_exit1`) and places a fresh attempt. The event is what later counts the retry, so
   the decision is never re-made, and a restart between the event and the placement places it
   on the next tick; if the campaign began stopping in between, the runner records
   `campaign.startup_retry_cancelled` (reason `campaign_stopping`) and fails the stage, so the
   audit trail never shows a retry that did not run. (An operator cancel marks every stage
   cancelled in the write that records the cancel, so there the cancel event itself says why
   no successor followed.) A campaign that starts stopping during the backoff records no retry
   at all. Exit 1 with new output, any other exit code, an
   unreadable digest or history, or a stop not confirmed stays a permanent failure exactly as
   before. While the stop confirmation or settlement is not yet recorded the stage waits, at
   most 15 minutes (`FACTS_WAIT_SECONDS`) from the failure's recorded end (item 5), then is
   decided on what is known (a permanent failure). A stopping campaign never takes a startup
   retry. The retried crash keeps its own `failed_permanent` row and receipt; it is subtracted
   from the scientific attempt count like a reallocation.
5. **Backoff, and the recorded end.** The first time the runner reads a startup failure it
   records `campaign.startup_failure_seen` once (match: the attempt id) with the failed row's
   `updated_at` as read then (`ended_at`, never later than the runner's clock). The facts wait
   and the backoff are timed from that recorded value, which a later write to the row
   (settlement) never moves. The next attempt after a startup failure is placed no earlier
   than 1, 3 and then 10 minutes after it (`BACKOFF_SECONDS`, by count of startup failures so
   far). It applies to every startup exit-1 retry, and to reallocation retries of a stage whose
   spec has `startup_retries > 0`. A spec without startup retries keeps the immediate
   reallocation retry it was approved with. Backoff only delays; it never adds an attempt. If
   the runner first reads the failure only after settlement wrote the row, `ended_at` is the
   settlement's time: later than the true end, so the waits are only longer.
6. **Holdout stages keep one attempt.** A one-time holdout claim refuses `startup_retries` at
   validation (so the submit default is never applied to one), and the runner never takes a
   startup exit-1 retry on a holdout stage. The ADR 0068 rule for a reallocation after the claim
   opened is unchanged.
7. **The stop tail is bounded for every stop cause after custody.** In the live check's stop
   tail, once an evidence read for a run that did not complete, retained no output and whose
   custody work had begun (`custody_work_begun` true) says the guardian stopped the exact group
   (`guardian_group_stopped`: sealed as exactly terminal, or reconciled by the provider's exact
   read), confirmation is awaited for at most `STOP_CONFIRM_SECONDS` (120 s) from the start of
   the tail, whatever the stop cause; before, only `container_exited_nonzero` had this bound
   (it keeps it, unchanged). Before custody (`custody_work_begun` false or unknown), and in
   particular for a pre-custody reallocation, the ADR 0257 route-window wait stays, so a slow
   provider confirmation is still classed as `PRECUSTODY_REALLOCATION` and never left early as
   inconclusive. A guardian that has not stopped the group keeps the longer bound. When the tail leaves at the short bound unconfirmed, the receipt carries
   `stop_tail_bounded: true`.
8. **An early tail end never releases exposure on an unconfirmed stop.** The executor's
   existing group-stop hold (`_unconfirmed_stop_held`, ADR 0266 item 5) now also holds any
   non-passed receipt marked `stop_tail_bounded` with neither `stop_confirmed` nor
   `provider_stop_confirmed` true, whatever its reason, until the guardian's confirmed stop of the
   exact group is reported to control as termination evidence (ADR 0160), bounded as a deferred
   finish. A confirmed stop is never held. This only adds holds.

## Why this cannot overspend or leave exposure held

- Every startup attempt is counted in `hold_attempts`, which the task budget and every per-task
  ceiling are checked against at submit and at approval; a stored spec's pool is exactly the
  `max_reallocation_retries` it was approved with (its `startup_retries` is 0), and it takes no
  exit-1 retry. Exit-1 retries never exceed `startup_retries`, which is in
  `worst_case_attempts`, so the number the experiment ceiling was checked over at approval
  bounds every billed attempt; reallocation room (outside that check) is spent only on moves
  before custody, as before.
- The campaign cap, the open-exposure rule and the attempt-number cap are untouched, and no new
  attempt is placed while the previous one is unsettled: the exit-1 rule requires the exposure
  closed, and placement still reserves through the existing path.
- A startup retry never settles, releases or reclassifies anything: the failed attempt's row,
  class, receipt and settlement are what they were.
- The shorter tail bound needs the guardian's own record that it stopped the exact group, and
  leaving early only changes when the child returns its receipt. The outcome is then held by the
  executor until that stop is confirmed to control, so the hold is never released earlier than
  before on less evidence.

## Not done, and limits

- "Six tries in 60 minutes" from the review is not possible without a schema change: an attempt
  number is limited to 1 to 5 by a database CHECK (`MAX_ATTEMPT_NUMBERS`). With the Salad
  defaults the pool is 4 fresh attempts, and the attempt-number cap binds first. There is no
  rolling time window: a window that refreshes would make the pool unbounded.
- The retry stays on the stage's recorded profile; the alternate-profile hold of ADR 0169 is
  applied before it and never bypassed.
- "Early" exit 1 has no time test. Control records no route-start time per attempt, so the rule
  rests on the recorded facts (code 1, empty or already-seen output, stop confirmed, settled)
  as the agents' rule does. An exit 1 with new output, at any time, stays permanent.
- The submit default is skipped wherever a per-task ceiling cannot cover the larger hold count
  (`hold_attempts` counts infra, reallocation and startup retries separately even though at most
  5 attempts can exist). On such profiles the stage keeps the reallocation pool of 2, takes no
  exit-1 retry, and reallocation retries stay immediate.
- "Recorded end" is the runner's first reading of the failed row, not a dedicated column (no
  schema change); it is within one runner pass of the failure unless settlement wrote the row
  first, which only lengthens the waits.
- The exit-1 reader scans earlier exit-1 crash receipts in the organisation, as the agents'
  rule does, once per runner pass while a candidate waits for its facts (at most 15 minutes).
- Resume-from-last-good-segment and a Salad profile that is not lowest priority (the review's
  round-3 items) are out of scope.

## Amendment 1: an explicit value survives the HTTP routes

"Unset" is read from the parsed request (`model_fields_set`), but `RetryPolicy` serializes a value
equal to its model default (`startup_retries: 0`, `infra_retries: 0`) as absent. The submit,
validate, standing-approval and submission-approval routes dumped their body and let the store
re-parse the dump, so an explicit 0 arrived as "unset" and the Salad default (2) was written in:
the stored spec and digest were those of the defaulted spec, not of `parse_spec(raw)`, and a
pinned `expected_spec_digest` computed from the raw spec was refused. Calling the store with the
raw request was not affected. These routes, the agent loop's submit adapter and the MCP
submit/validate/render tools now dump the spec with `request_payload` / `author_spec_json`
(`campaign_salad_retry_default.py`), which writes back the Salad-default retry keys the author
set on a Salad stage. No canonical serialization or digest rule changes: an explicit 0 is stored
and digested as absent (equal to `spec_digest(parse_spec(raw))`), and an unset key still gets the
default exactly as before. The idempotency payload digest of a request with an explicit 0 now
includes that key (same request, same digest; a replay of such a request recorded before this
fix under the same key is refused as a different request), and the same key reused for the
unset and the explicit-0 form is refused, since they mean different specs. Tested over HTTP in
`tests/test_salad_retry_default_http.py`.

## Tests

`tests/test_startup_retry.py` (policy and digest, holdout refusal, backoff schedule, a burst of
three reallocations in under 20 minutes on a fake clock that succeeds, backoff timing, the pool
bound and task budget, a legacy spec's immediate retry, exit-1 retry with its event, exit 1 with
real output failing permanently, the shared pool, the facts wait, the holdout runner check, the
recorded-facts verdict at its boundaries, and the submit default); `tests/test_startup_stop_tail.py`
(six stop causes each settling within 5 minutes of the guardian's stop after custody, the
route-window wait before custody and without the guardian's stop, and the executor hold of a
bounded tail). The runner tests also cover: an exit-1 crash on a stage with alternates and a
provider-confirmed termination still held; a stored spec never retrying an exit 1; exit-1
retries ending at `startup_retries` and sharing the pool with reallocations; the facts wait
expiring into a stage failure; a stop after the retry was recorded (cancelled event) and during
the backoff (no event); and the reader ignoring concurrent and sibling-stage crashes.
