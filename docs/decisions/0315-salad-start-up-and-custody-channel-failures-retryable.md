# ADR 0315: Salad start-up and custody-channel failures are retryable infrastructure

## Status

Accepted (control, executor and guardian parts). Amends
[ADR 0227](0227-provider-read-failure-runtime-exit-retryable.md),
[ADR 0293](0293-custody-calls-survive-a-slow-guardian.md),
[ADR 0299](0299-salad-first-call-deadline.md),
[ADR 0300](0300-salad-exit-before-custody.md) and
[ADR 0307](0307-salad-live-check-ends-on-a-fenced-stopped-group.md). New failure class
`infra_salad_custody_unavailable`. Guardian `reservations` columns `workload_conn_bound`,
`workload_conn_served`, `workload_conn_cut_off`, `workload_conn_input_cut_off` and
`first_bound_at` added in place by its own
startup column check (defaults keep every existing row's meaning). Additive, optional fields on
the recorded guardian final (`input_pull`, `last_refusal_provider_unknown`, `workload_exit_code`,
`workload_connections`), stored only when set, so existing finals keep their shape and digest. No
control schema change, no control migration, no spec, plan or contract digest change, no image.
Widths, frames, money caps, holds and the live `first_call_deadline_seconds` and
`salad_first_step_requeue_minutes` settings are unchanged.

## Context

In a Salad run on 2026-12-14 about 40% of node starts failed in one start-up family, and two
further attempts were lost on the custody channel after their stages had run:

1. **Identity timeout lost the ADR 0300 race.** The runtime printed `failed / custody /
   identity_timeout` before any custody call. When control's lease fence reached the guardian
   before the exit or Salad's restart did, the first stop cause was `control_cancel`, which ADR
   0300's rule does not accept, so the attempt was not classed as a start-up failure at once.
2. **The stop tail held the route.** The live check of such a run then held its route for the
   whole stop tail (about 75 to 100 minutes) before it settled as retryable infrastructure.
   ADR 0307's early exit is in the poll loop and needs two consecutive stopped reads; once the
   lease is fenced every heartbeat is refused, the pass ends at the heartbeat, and the loop
   leaves through control's cancel before it can count them. The stop tail then waits for the
   route window (ADR 0257) because custody never began (ADR 0270 shortens it only after custody
   began), and a guardian stopped on `control_cancel` never reports the provider's confirmation.
3. **A silent start-up was classed permanent.** A container that made no custody call for the
   whole 1200 s run limit was stopped by the guardian's running cap and classed
   `failed_permanent` / `salad_not_passed`. The first-call deadline (1200 s) equalled the run
   limit, and the running cap's `deadline` stop is checked first, so the retryable
   `start_silent` stop (ADR 0299) never came. The "no custody call ever made" retry branch did
   not fire either: it needs the guardian's `custody_work_begun: false` inside its route-limit
   record, and that record lacked the word, although the same guardian's status copied into the
   live receipt said `custody_work_begun: false`.
4. **A reported custody-channel failure was classed permanent.** A runtime whose failure report
   (`POST /v1/workload/failed`) is accepted does not exit; it waits for the guardian's stop. So
   no exit code and no container log are recorded, the exit rules (ADR 0227, 0293, 0300) never
   see it, and it falls through to `salad_not_passed`. Two attempts went this way with first
   stop cause `workload_failed:input` (an input pull that stalled part way) and
   `workload_failed:custody` (an output upload refused because the guardian's own fresh provider
   read failed). The better the runtime behaves (it reports), the worse the classification.
   The second also showed that the guardian counted provider-read refusals only for input reads,
   and answered every refusal 401, which the runtime treats as final.

## Decision

### 1. Identity timeout before custody, whatever the stop order (control)

`campaign_provider_salad._identity_timeout_before_custody` classes an attempt
`failed_transient` / `infra_salad_exit_before_custody` (ADR 0300's class: the start-up pool,
its 1/3/10-minute backoff and settlement unchanged) when all of these hold:

- the guardian's frame is `stopped` or `reconciled` and its first stop cause is
  `container_exited_nonzero`, `allocation_changed` or `control_cancel`;
- the receipt's `custody_work_begun` (the guardian's status) is exactly `false`, and the final
  records no workload exit code, no output retained, no `retained_before_move`, no start-failure
  loop; no receipt output and zero output bytes;
- the guardian's container-log read holds runtime status lines, the last failed one is
  `custody` with detail `identity_timeout`, and no line names `entry` or `entry_timeout`;
- the events record, when read, names at most one machine and no non-zero exit code other than
  1 or 143. An events read that answered nothing or could not be made does not veto, because
  the container-log record already proves the exit.

Two or more machines stay a provider move (`infra_salad_reallocated`), and so does a final that
is the guardian's own move record (`_move_evidence` `move_record`: `allocation_uncertain` with the
`allocation_changed` stop, or the provider-reconciled close), whatever the events read says: the
rule never applies to it, so the rules before this ADR decide it as they did in v0.147.1. The
guardian-side exit rules (ADR 0227's read failure and safety stop, ADR 0293's late guardian)
still decide first.

This is the first rule where the container's status line *selects* a class. It counts only
together with the guardian's positive "no custody work": the identity fetch comes before every
custody call, so stage code cannot have run and printed it afterwards. A workload that forges
the line gets only the bounded start-up-pool attempts, each with its own hold, and no output.

### 2. The live check's stop tail ends once a pre-custody failure's group is stopped (executor)

`salad_live_check` treats one evidence read as "failed before custody" when the guardian says
`custody_work_begun: false`, no output is retained, and either the guardian's container-log tail
holds a failed runtime status line (none naming `entry`/`entry_timeout`) or the guardian's own
stop cause is the container's non-zero exit.

- **Stop tail:** two consecutive observes that read the exact group `stopped` with all four
  instance counts zero, on such a run, end the tail with
  `stop_tail_ended: runtime_failed_before_custody_provider_stopped`. Control has then recorded
  the termination, so the executor classifies at once instead of holding.
- **Poll loop:** the same facts end it early (`route_ended`
  `runtime_failed_before_custody_provider_stopped`), fenced or not.
- A failed read, a stopped read that flips back, a running group, unknown counts, custody begun
  or unknown, or retained output reset the count and keep today's bounds. Classification and
  charging are unchanged; no operator action is needed.

### 3. A deadline stop before any custody call is retryable (control; clamp withdrawn)

- **Deadline (withdrawn):** v0.148.0 first shipped a per-frame clamp, using
  `min(configured, max(run_limit // 2, run_limit - 300 s))` as the first-call deadline so that
  `start_silent` would always come before the running cap. It is withdrawn (operator decision,
  same release line): the two clocks do not start together. The first-call deadline counts from
  the first read that showed a machine assigned (`instance_seen_at`), while the run limit counts
  from the instance first seen running. A machine still being placed or pulling its image is
  assigned well before it runs, so the clamp could stop a slow-placing frame as `start_silent`
  before its run limit had really been used (live, a node slower than 900 s to make its first
  call after assignment would have been stopped early at 1200 / 1200), and it broke two
  existing guardian tests that use short run limits. The guardian again uses the configured
  `first_call_deadline_seconds` unchanged, as in v0.147.1, and the `start_silent` record names
  that value. When the configured deadline is not shorter than the run limit, the running cap's
  `deadline` stop may still come first; the retry branch below is what keeps that stop retryable.
- **Retry branch:** `campaign_infra_retry.deadline_stop_before_first_call` lets ADR 0299's
  retryable `infra_salad_provisioning_overrun` branch accept a `deadline`
  stop (route limit or running cap) of a placed machine whose route-limit record lacks
  `custody_work_begun` when the live receipt's guardian status says `false` and every other fact
  is positive: first stop cause `deadline` or unrecorded, a route-limit record (an instance was
  seen), nothing ran per the receipt, no container log, workload exit code, retained output,
  `retained_before_move` or start-failure loop, and no events read showing an exit. A route
  record that says custody work began is a contradiction and keeps today's class. An answered
  events read with no exit keeps ADR 0303's start-up-pool class. Why the route-limit record
  lacked the word at that moment could not be established without the guardian's records; both
  words come from the same guardian, so either now counts.
- **No operator-config warning.** The brief asked to flag a `first_call_deadline_seconds` at
  least the smallest profile stage limit. It was left out: the value lives in the guardian's
  config (validated by `validate_guardian_tunables` / `--check-config`), while the profiles'
  run limits live in the control process, so the check would need new wiring across two
  processes. With the clamp withdrawn the tie can happen again, but a running-cap stop with no
  custody call ever is retryable through the retry branch above, so the warning is still not
  needed for correctness; it remains a possible follow-up.

### 4. A reported custody-channel failure is retryable infrastructure (B1, control)

New class `infra_salad_custody_unavailable`, decided by
`campaign_provider_salad._reported_custody_failure` just before `observe()`'s final
`salad_not_passed` return. It is infrastructure, retried within `retry.infra_retries`
(`PLACEMENT_RETRY_CLASSES`), and settles like every other retryable Salad infrastructure class
(the whole bounded hold on a clean final, or the recorded charge). It needs:

- the guardian's first stop cause `workload_failed:input` or `workload_failed:custody`;
- no workload exit code recorded, no output kept (final or receipt), zero output bytes, and no
  runtime status line naming `entry` or `entry_timeout`;
- one guardian-side record of trouble on the custody channel:
  - `read`: `workload_read_failures >= 1` and `last_refusal_read_failure`;
  - `provider_unknown`: the guardian's last refusal was `provider_unknown` and it recorded a
    failed provider read of its own at most 300 s before that refusal
    (`last_refusal_provider_unknown`; the guardian's status gains `last_workload_refusal_at`; both
    records are deduplicated per 60 s, so a failure recorded up to 60 s after the refusal's record
    also counts). The advisory refusal code alone, or with a read failure from long before, is
    never enough;
  - `late`: it answered this frame's custody call late within the ADR 0293 window (360 s before
    its first stop);
  - `input_cut_off` (`input` only): it served at least one input range but fewer than the
    verified manifest plans (`input_pull`), **and** it cut off at least one reply to one of the
    frame's *input* calls mid-write (`workload_connections.input_cut_off`, decision 7): a stall
    on its side of the pull. The frame-wide `cut_off` does not count: a reply on another path
    (e.g. an output chunk) cut off earlier in the run and retried fine says nothing about a
    later partial pull, which may be a corrupt chunk. A final without `input_cut_off` (an older
    guardian) gives no `input_cut_off` evidence.

Reasons `entry`, `entry_timeout`, `output`, `manifest` and `install` never qualify. The runtime
reports every `input_*` failure as `input`: the transport failure `input_fetch`, and also the
integrity checks it makes *during* the pull (`input_chunk`: a range that does not decode or a
stored chunk whose sha256 or size does not match its index; `input_file`: a file whose sha256 or
size does not match; `input_size`: the running size check). So the report cannot tell a spec or
data error from the channel, and an incomplete pull alone is not evidence: a snapshot with a
corrupt middle chunk fails part way, the same way on every retry. It counts only next to the
guardian's own record of a stall (an input reply cut off mid-write) or the `read` or `late` evidence
above, none of which a corrupt chunk causes. With no guardian-side evidence the attempt stays
`salad_not_passed`. Telling `input_fetch` apart in the report itself needs the image change
listed under Deferred.

New recorded-final fields, additive and present only when set: `input_pull` (`served`,
`planned`; the guardian's input status gains `planned_ranges`), `last_refusal_provider_unknown`
and `workload_exit_code` (the exit code the workload's own failure report carried).

### 5. Output refusals on a failed provider read are counted (B2, guardian)

`salad_safety_service._bound_workload` now counts output-plan and output-chunk calls refused on a
failed or timed-out provider read in `workload_read_failures` and sets
`last_refusal_read_failure`, as input reads already did (`PROVIDER_READ_COUNTED_PATHS`). These
calls verify (and charge) their token for the bound machine before the provider read, like the
input read. The failure report and the claim, whose tokens are checked only after the read, are
still not counted. This gives decision 4 its evidence for upload failures.

### 6. A refusal on the guardian's own failed provider read answers 503 (B3, guardian)

Such a counted refusal (input read, output plan or output chunk) is marked `custody_transient` and answered 503 over HTTPS instead of 401
(`custody_refusal_status`). The runtime already in the images lists 503 in
`CUSTODY_RETRY_STATUSES`, so it pauses and retries the call; no image rebuild is needed. Identity
and scope refusals, and every other refusal, keep their status (401 for identity and scope). The
refusal itself, its count and the guardian's admission rule are unchanged.

### 7. Per-frame workload connection counters (B4, guardian, executor)

- **Per frame** (guardian `reservations`, each capped at 1,000,000): workload calls that
  authenticated and were bound to the frame (`bound`), replies fully written (`served`) and
  replies cut off mid-write (`cut_off`), and of those the replies to input calls, manifest or
  range (`input_cut_off`, the only cut-offs decision 4 counts).
- **Guardian-wide** (process memory only): connections accepted, TLS handshake failures,
  connections dropped at the header alarm before a handler dispatched, and (decision 8) calls
  refused at the token pre-check. A header-alarm drop has read no token yet, so it cannot be tied
  to a frame. A frame's status reports `header_drops_since_bind`: the guardian-wide drops since
  the frame was first bound in this process. It is absent after a guardian restart.
- **Counting:** a call's bound, served and cut-off counts are kept in memory and written once
  per loop pass in one transaction (status merges counts not yet written), never as extra
  commits per call on the loop thread (ADR 0293). A header-alarm drop is counted inside the
  handler (`SafetyHandler.handle_one_request`): the standard library's handler catches the
  alarm's `TimeoutError` itself and only closes the connection, so the exception never reaches
  the server's `finish_request`. A counter there would always read 0.
- **Recorded final:** an optional `workload_connections` field with these counts (and decision
  8's lead), left out when nothing was counted; its `input_cut_off` is optional (stored only
  when set, never above `cut_off`). If a record would exceed the stored-final size
  limit, this field is dropped first, before the stop cause.
- Input ranges served against planned are `input_pull` (decision 4). Nothing secret is
  recorded: no token, address or body.

### 8. Identity token timeout: finding and diagnostics (B5, guardian)

- **Finding: no guardian- or control-side code cause.** The runtime fetches its identity token
  from Salad's instance metadata service inside the container (`HTTPSCustody.identity`,
  ADR 0306: 10 s per try, 90 s budget). The guardian and control are not on that path, so
  nothing on our server side can make the fetch wait. Without a token the runtime cannot report
  the failure to the guardian either, which is why `identity_timeout` shows only in the
  container log.
- **Diagnostics instead,** secret-free and bounded: the guardian records when a frame's first
  workload call authenticated and was bound (`first_bound_at`, set once) and reports the whole
  seconds from the instance first seen running to it
  (`workload_connections.first_bound_after_running_seconds`, kept on the recorded final), and
  counts calls refused at the token pre-check guardian-wide (`identity_precheck_refused`). A
  start-up stuck in the identity fetch then shows as no bound call or a long lead, not as a
  guardian refusal.

## Safety

- Every new retry is inside an existing bound: decision 1 spends the start-up pool
  (`max_reallocation_retries + startup_retries`), decisions 3 and 4 spend
  `retry.infra_retries`, each attempt with its own grant, hold, receipt and settlement. No money
  cap, hold, width, frame or guardian stop rule changes; nothing is charged more.
- Container-log lines are untrusted. They only narrow the guardian's records, except in
  decision 1, where the line selects the class only next to the guardian's positive "no custody
  work". The residual risk is stated there.
- Decision 4 accepts only guardian-recorded evidence. A workload that reports `input` or
  `custody` on purpose gets a retry only where the guardian really refused its calls on a failed
  provider read, answered late, or cut off an input reply mid-way through a partly served input, and at
  most
  `retry.infra_retries` extra attempts, with no output.
- Decision 6 changes only the status code of a refusal the guardian already makes. The runtime's
  retry of 503 is bounded by its own custody limit.
- Decisions 2 and 7 change no classification and no charge.

## Mixed versions and deploy order

- Control and the executor run from the same install. Restart both together: an older control
  reading a final with the new fields would refuse it (the stored final forbids unknown fields).
  For the same reason, rolling control back to v0.147.1 after v0.148.0 recorded such finals
  breaks loading them (see docs/recovery.md).
- New guardian, old control and executor: the new status fields are ignored by the older
  projection; input, output-plan and output-chunk refusals on a failed provider read answer
  503 (retried by the deployed runtime).
- Old guardian, new control: no `input_pull`, counters (so no `input_cut_off`), refusal time or output-refusal counts are
  sent, so only the `read` (for input reads) and `late` evidence of decision 4 can apply;
  the rest stays as today. Decision 3 (the retry branch) is control-only.
- Needs a guardian, control and executor restart. No migration, no image.

## Deferred (needs runtime image rebuild)

Implemented in the next release (CHANGELOG Unreleased) by
[ADR 0317](0317-runtime-reports-input-fetch-and-backs-off.md) (the
`input_fetch` reason with its control rule, bounded backoff, identity timings); the runtime
parts take effect once the rebuilt image is rolled out. The original list:

`workloads/gpu_runtime_v1/runtime.py` is baked into the images, so these wait for a separately
built, pinned and rehearsed image:

- Keep the transport reason in the failure report: `failure_reason` folds `input_fetch` into
  `input` together with `input_digest`, `input_size` and `input_item`. Add `input_fetch` to
  `WORKLOAD_FAILURE_REASONS` (`salad_workload_contract.py`) and the runtime's `FAILURE_REASONS`,
  or carry the closed step in the body (`_failed` requires exactly `binding`, `reason`,
  `exit_code`), so a true spec error such as `input_size` can be told apart without the
  guardian's evidence.
- Back off on refusals, not only on transport failures, in `_put_file` and `fetch_input`, with a
  budget of a minute or two for an upload of completed outputs.
- Optionally, identity-fetch timings (tries, elapsed, last failure kind) in the runtime's own
  status line, next to decision 8's guardian-side lead.

## Amendment (ADR 0317, 2026-12-14): the pull record survives the stop; a bad input stays permanent

- **`input_cut_off` is reachable.** As first shipped, the guardian dropped the input session when
  it accepted the failure report (as on any stop), and `status()` then reported only
  `ticket_held=False`, so the executor projected no `input_pull` after the stop and decision 4's
  `input_cut_off` could not fire. The guardian now keeps the served and planned range counts of a
  dropped ticket (in memory, bounded, outside the budget record) and reports them after the stop
  ([ADR 0317](0317-runtime-reports-input-fetch-and-backs-off.md) decision 3). A guardian restarted
  since the drop still reports no pull, which gives no evidence.
- **A guardian verification failure is never retryable.** When the bytes control returned for the
  input (manifest or chunk) fail the guardian's own verification, the final carries
  `input_verification_failed`, and control retries neither an `input` nor an `input_fetch`
  report, whatever evidence decision 4 finds. An older image's `input` report after such a
  failure is therefore permanent even with `read` evidence.

## Amendment (Unreleased, 2026-12-18): a stale-heartbeat refusal of an input call answers 503

Three parallel Salad pulls ended `incomplete_pull (X of 29 inputs)`. The guardian served input
calls back to back on its one thread and left control's heartbeats unanswered
([ADR 0286](0286-guardian-https-drain-between-frames.md) amendment of the same date). Once the
platform's heartbeat was `WORKLOAD_HEARTBEAT_FRESH_SECONDS` (30 s) old, an input call was refused
401. The runtime treats 401 as definite, so the pull ended on the first refusal with no retry.

- **503 for this one refusal.** Decision 6 is widened by exactly one case. An input call
  (`/v1/workload/input`) can be authenticated and bound to the frame, before its stop deadline,
  and still be refused only because the platform's own controller heartbeat is stale. That
  refusal is marked `custody_transient` and answered 503. The runtime already in the images
  backs off and retries it inside its 120 s transient budget, so no image rebuild is needed. The
  input path is read-only and already charged per request, so a retry gains no authority. The
  refusal code (`workload_rejected`) does not change. These all stay 401: a stale-heartbeat
  refusal on any other path (begin-once, output plan, output chunk, retain, failure report,
  claim), a refusal at the stop deadline, the first-bind refusal of an unbound frame, and every
  identity or scope refusal.
- **Counted on the frame (guardian, executor, control).** Each such refusal adds 1 to
  `input_heartbeat_refusals` on the reservation (capped at 1,000,000). Guardian `status()`
  reports it. The executor projects it onto the stored guardian final only when it is 1 to
  1,000,000. The stored shape of a run without it is unchanged.
- **Named only on a short pull.** For an `input_fetch` report, decision 4 accepts
  `heartbeat_stale` as evidence only when the guardian's pull record is short
  (`0 <= served < planned`): "S of P input ranges served, N input call(s) refused on the
  platform's stale controller heartbeat". This is the case ADR 0317 already proves transient
  (the entry starts only after a complete pull), so the count names the likely cause and never
  widens what is retryable. The count carries no time: a refusal the runtime retried through
  early in the pull is still named if the pull later ends short for another reason, which is
  why it is not trusted on its own. A complete pull, or a run without a pull record, gets no
  evidence from it. It is checked after `input_cut_off` and before the generic
  `incomplete_pull`. An `input` report is never made retryable by it, because it may be a
  corrupt chunk the runtime caught itself.
- **Schema.** There is one new `reservations` column, `input_heartbeat_refusals INTEGER
  DEFAULT 0`, in the guardian's own `service.db`, added in place by the existing column
  migration. Reads treat a missing value as 0, and an older binary ignores the column. There
  is no control-plane schema change.

## Other follow-ups (not in this change)

- Expose the guardian-wide connection counters (accepted, handshake failures, header-alarm drops,
  identity pre-check refusals) on a guardian status or log line; today only
  `header_drops_since_bind` leaves the process.
- Extend the ADR 0293 late record beyond begin-once and retain to input and output-chunk calls.
- Serve input and output-chunk calls from the loop's last recent provider observation instead of
  a fresh read per call, so a slow provider API does not stall custody for every running frame
  (ADR 0227 "Option evaluated, not taken"; a design change needing its own review).
- Settlement: both custody-channel attempts settled the whole hold against an estimate far
  below it (low priority).
