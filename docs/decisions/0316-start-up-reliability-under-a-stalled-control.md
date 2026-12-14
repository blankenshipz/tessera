# ADR 0316: Start-up reliability under a stalled control

## Status

Accepted (control, executor and CLI parts). Amends
[ADR 0310](0310-runner-review-lookups-read-without-the-write-lock.md),
[ADR 0278](0278-salad-startup-and-failure-losses.md),
[ADR 0289](0289-disk-pressure-prune-every-tick.md),
[ADR 0311](0311-scheduled-backup-evidence-retry-and-pre-prune.md),
[ADR 0215](0215-salad-infra-retry-default-and-accounting-cause.md),
[ADR 0270](0270-startup-failures-share-a-bounded-pool-with-backoff.md),
[ADR 0150](0150-deferred-launch-delegated-preclear.md),
[ADR 0046](0046-automatic-not-started-reconciliation.md) and
[ADR 0075](0075-executor-worker-credential-cancels-own-route.md).

No control schema change, no migration, no guardian change, no image, no spec, plan, contract
or stored-final digest change. One new optional spec field,
`retry.wait_for_person_on_declined_review` (dropped from the dump while `false`, so stored specs
keep their digest). Three new optional retention policy keys (dropped from the policy digest
while unset). New events `execution.lease_stall_credited`, `campaign.salad_stop_retry_refused`
and `campaign.stage_review_declined`. Money caps, holds, widths, frames, guardian stop rules,
`first_call_deadline_seconds`, `salad_first_step_requeue_minutes`, `LEASE_SECONDS`, the sealed
scorer and the runtime image are unchanged. Control and the Salad executor need a restart; the
CLI change takes effect on the next command.

## Context

A start-up smoke of v0.148.0 on 2026-12-14 (10 campaigns, 18 attempts, 130 c of a 200 c cap)
ended with 6 campaigns succeeded and 3 failed. The failures and stalls had one shared
background: for about 20 minutes control's writes stalled (14 slow write transactions of 5 s or
more, up to 53 s) while the disk-pressure prune ran and deleted a 17 GB backup bundle.

1. **Reads that look like writes.** The journal's `slow_write_transaction` lines named the
   pre-approval and review-delegation lookups. Four of the five sites already read without the
   write lock since ADR 0310 but log through the same helper; two were real `BEGIN IMMEDIATE`
   blocks. The live database is in **rollback-journal mode**, so any read snapshot holds a
   shared lock and **parks every writer** at commit until the read ends. Reading without the
   write lock is not enough; the reads must be short. Those lookups scanned `events` by JSON
   payload with no usable index.
2. **Leases expired because control stalled.** One campaign's first attempt waited at the start
   (`lease_window_short`) while writes were locked, so its lease ran out: nothing sent, free,
   retried. Its second attempt launched and its lease was fenced two minutes later; the stop
   ended `salad_not_passed` and the campaign failed permanently at 13 c. Which rule refused the
   retry of that stop was **not verified** (the stored final and receipt were not read).
3. **CLI submits said "unreachable".** Submits timed out at 30 s, shorter than control's 45 s
   lock wait, and printed "Control service unreachable or refused". Retrying with the same
   idempotency key worked each time.
4. **A declined review waited for a person.** A plan review the review delegation declined
   (`total_cap`) went to a person and sat for 20 minutes holding its hold; left alone it waits up
   to the 23 h decision expiry.
5. **Prune and backups.** The prune never opens the live database; it verified the ~17 GB
   bundles several times per pass and removed one with a single tree delete. The stalls are
   inferred to be I/O contention (page-cache eviction, the unlink, or both); no I/O metrics
   exist. The scheduled backup does hold a shared read on the live database for the whole copy.

## Decision

### 1. Pre-approval and runner reads are short and lock-free (control; amends ADR 0310)

- The slow runner transaction line names its lock kind: `lock=write` (`runner_connection`) or
  `lock=shared` (`runner_read`). The `slow_write_transaction` prefix is unchanged.
- `bound_review_delegation`, `covered_provider` and `recorded_profiles` are memoised in a
  bounded (4096 entries), thread-safe memo keyed by kind, id and database identity. A found event
  is cached; "no event" is cached only from a connection that has not written. In-memory
  databases are never memoised, and any memo error falls back to the database read.
- The delegated pre-approval is planned in a `runner_read()` and committed in one short
  `runner_connection()` that re-reads the plan's basis (campaign cap, status, org; approval
  status and expiry; delegation id, terms digest, expiry, status, revision, revocation; placed
  provider) by primary key. A changed basis writes nothing and re-plans once; it records no
  `preapproval_declined` event.
- The runner's `_campaign`/`_rows`/`_one` reads, the context and carry-over reads and the first
  `stopped_no_output_refusal` read use `runner_read()`.

### 2. A lease does not expire because control stalled (control, executor; amends ADR 0046, 0075, 0278)

- Control keeps an **in-process** record of database stalls of 2 s or more (at most 256
  intervals, 30 minutes of history, empty at start), fed from the runner connections, the
  command write path and the online backup copy.
- A soft lease lapse is not a problem while it is within `min(300 s, recorded stall since the
  last renewal)`. Worker heartbeat age gets the same credit (cap 300 s) in both
  `require_ready_worker` and the runner. Hard expiry, epoch and missing-lease checks are
  unchanged and run first.
- The executor renews a lapsed lease **only before the route** (lease-held phases or awaiting a
  lease, not in flight); route-started and executing renewals and the HTTP renewal route's
  refusal of a lapsed lease are unchanged. A renewal with under 60 s of soft life left gets a
  20 s budget (up to 10 tries).
- At most once per lease, a short pre-route lease's hard expiry is credited by the recorded stall,
  capped at 600 s and at the grant's and worker credential's expiry (the `audience='worker'`
  credential the worker registry binds in the grant's project; no credit when it is not live), in one write transaction
  that re-checks the phase, lease, epochs, active grant, no observation, no provider id or
  create/start effect and no earlier credit (`execution.lease_stall_credited`). The shortfall is
  measured with the executor's 120 s window margin, as the executor measures it; crediting only
  the bare shortfall would leave the executor deferring a second later. Anything else requeues
  at 0 as before.

### 3. A control-fenced stop with nothing run is retryable infrastructure (control; amends ADR 0278)

- A new rule, not opt-in, classes a `salad_not_passed` stop as `infra_salad_stopped_no_output`
  (spending one `retry.infra_retries`) only when every record shows nothing ran and nothing was
  kept, custody work never began, the first stop cause is `control_cancel` with a control-side
  cancel cause, and control's own records show the fence came from control's liveness (a recorded control stall
  overlapped the lapse), not from an owner, agent or operator cancel or a stopping campaign. The opt-in
  `retry_salad_stopped_no_output` rule still runs first.
- Whose cancel it was is read from control's rows, never from the receipt. The live driver's
  own stop always records one `execution.grant_cancel_requested` through its reduce-only worker
  cancel; that one is allowed only when its actor is the operation's worker principal and the
  route state's `stop_provenance` says `cancel_authority == "executor_worker"` for that same
  principal. A cancel by anyone else (a person, the campaign, an agent, an operator), a second
  cancel, or no recorded cancel refuses.
- The lease lapse must be shown as an ordered chain: the grant's latest lease was last renewed,
  then passed its soft expiry unrenewed, then the worker's cancel was recorded, then the grant
  was reconciled; and control's in-process stall record overlaps that last renewal window. A
  lease that merely expired before the grant was reconciled is not enough.
- Limit, stated plainly: a refused lease renewal writes no durable row and the stall record
  lives only in the control process. After a control restart, or when the stall happened in
  another process, the lapse cannot be attributed to control and the rule refuses
  (`control_stall_unrecorded`). A durable fence event is the follow-up that would lift this.
- Fail closed on unread events (owner decision): an events read that was not answered
  (`unavailable`, `log_quota_exhausted`, anything but `read` or `empty`) refuses with
  `start_events_unreadable`; the attempt keeps `salad_not_passed`.
- Consequence: with an answered events read and no exit, ADR 0303's startup class
  (`infra_salad_startup_no_work`) classes the same records first and already retries them.
  This rule therefore adds no live shape today; it is a second, stricter check behind ADR 0303
  and the place a refusal code is recorded. A control-fenced stop whose events read failed is
  not retried.
- The rule is re-read inside the transaction that writes the attempt. Any refusal records one
  `campaign.salad_stop_retry_refused` event with the rule and refusal code, so the reason a
  stop was not retried is readable next time. The failure report does not show the code yet.

### 4. CLI says "slow", not "unreachable" (CLI)

- All eight CLI transports classify a failed control call through one helper:
  `Control service slow (timed out after N s)`, with "the request may still complete; retry with
  the same idempotency key" (naming the key the call carried) for writes and "safe to retry" for
  reads; `Control service not running or refusing connections`; `Control service unreachable
  (<error class>)`; `Control service answered with an unreadable body` for a 2xx reply that is
  not JSON. HTTP error statuses are relayed as before.
- The stderr JSON gains `kind` (`timeout`, `refused`, `unreachable`, `bad_body`) and
  `"retryable": true` for a timeout. The exit code stays 1. `campaign status` records the kind
  next to each failed read.
- Writes wait 60 s, above control's 45 s lock wait; reads keep 30 s (the proposal review keeps
  15 s); artifact fetches keep 300 s. `TESSERA_CLI_TIMEOUT_SECONDS` overrides, clamped to
  5-300. No token, header or URL is printed.

### 5. A money-cap review decline fails the stage at 0 (control, executor; amends ADR 0150)

- When the review delegation declines a still-pending plan review and **every** code is a money
  cap of the recorded pre-approval (`total_cap`, `attempt_cap`), the stage no longer waits for a
  person. The attempt is unwound; once its grant is reconciled at exactly 0 the attempt ends
  `failed_permanent` / `review_declined_by_delegation`, `campaign.stage_review_declined` records
  a plain-language detail, and the stage fails. No scientific retry is spent. If the unwind
  finishes but the grant is not reconciled at exactly 0, this path does not explain it: the
  attempt ends through the ordinary pre-route abandon handling (`t1_salad_unclaimed`).
- The review rule's stage-level `review_cap_exceeded` (the stage's hold above the rule's
  per-attempt cap) writes no pre-approval, so it is not covered: that stage still waits for a
  person, as before.
- Any other or mixed code (`digest_mismatch`, `preapproval_expired`, `evaluation_error`,
  `program_budget_unavailable`, unknown) keeps today's person path. A person-approved review is
  never failed. A stage can keep the person path with
  `retry.wait_for_person_on_declined_review: true`.
- The delegated `total_cap` counts released attempts, so a campaign that retried can be declined
  for cap while nothing is held. Whether it should count only spent money is an **open owner
  decision**; this release does not change it.

### 6. Salad infra retry default 3 where the caps cover it (control; amends ADR 0215, 0270)

- At submit, a Salad stage without an explicit `retry.infra_retries` gets 3 only if the trial
  validates, the profiles fit, and the stage's final worst case (`max_exposure_cents` times its
  worst-case attempts, start-up default included) is within the campaign cap; otherwise 2 under
  exactly the v0.148.0 rules. The start-up default stays 2. `RetryPolicy` model defaults are
  unchanged (0 / 0), so stored specs keep their meaning and digest; an explicit 0 is kept.
- `MAX_ATTEMPT_NUMBERS = 5` still caps a stage at five attempt numbers, free `not_started`
  requeues included. Raising retries cannot go past it without a schema change.

### 7. Prune and backups do not stall control (control; amends ADR 0289, 0311)

- Each retention pass verifies a bundle once (a per-pass memo keyed by manifest hash and the
  full file identity) instead of several times; a changed identity forces a fresh hash.
- While live work exists (an attempt holding a route or an unexpired execution lease, probed by
  one short read-only query; any error counts as live) bundle reads are paced
  (`maintenance_read_mib_per_second`, default 64, 0 = unlimited, floor 48) in 1 MiB chunks with
  page-cache hints where the platform has them.
- A bundle is deleted by first renaming its manifest to `*.deleting` (listing skips it), then
  truncating large files in 1 GiB steps with a pause, then unlinking. A file with another hard
  link is only unlinked, never truncated. An apply, a pressure pass and every ordinary timer tick
  (under the maintenance and pass locks, skipped while either is held) finish leftover
  `.deleting` bundles.
- A pressure prune may be deferred while live for at most `pressure_defer_max_minutes`
  (default 120, 0 = never defer); a scheduled backup for at most
  `scheduled_backup_defer_live_hours` (default 6, 0 = never defer). The two deferral streaks do
  not reset each other. Unset keys are not in the policy digest.

## Safety

- No money cap, hold, settlement, width, frame or guardian rule changes. Every retry keeps its
  own grant, hold, receipt and settlement; decision 3 spends the existing infra retry budget,
  decision 6 only changes the default where the cap already covers the worst case.
- Stall credit is bounded by stalls control itself measured, by fixed caps, and by grant and
  credential expiry; it never applies once a route started, and hard credit applies once per
  lease. A restart empties the record, so a restart gives no credit.
- Decision 1 never writes from a stale plan: the commit re-checks the basis by primary key.
- Decision 5 fails a stage only after the hold is reconciled at 0, so nothing was sent and
  nothing is held.
- Decision 7 never deletes a bundle without the same manifest check; deferrals are bounded, so a
  full disk is still pruned.

## Mixed versions and deploy order

- Restart control and the Salad executor together, in an idle window: decision 5 fails
  campaigns that are already waiting on a money-cap declined review.
- Rolling back to v0.148.0 is safe for stored data except: an older control refuses a spec that
  sets `retry.wait_for_person_on_declined_review` (unknown field), and a `*.deleting` bundle left
  mid-delete must be removed by hand or by the newer version. An older control rejects a policy
  that sets the new retention keys.
- No guardian restart, no migration, no image.

## Deferred

- **WAL.** The live database is in rollback-journal mode, so any read snapshot (including the
  scheduled backup's copy) parks writers. Switching to WAL offline
  ([ADR 0268](0268-offline-wal-switch.md)) is the recommended operator follow-up.
- Which condition refused the smoke's permanent stop is not verified; the refusal code is now
  recorded for the next one.
- The refusal code is not yet in the campaign report's failure table.
- Whether the stalls came from page-cache eviction, the unlink, or both is not measured.
- The delegated `total_cap` counting released attempts (open owner decision, decision 5).
- The five-attempt-number limit (decision 6).
- Declined review decisions stay `pending` until their 23 h expiry; whether the pending-approval
  listing still shows them was not checked.
