# ADR 0298: A Salad read outage delays launches and never spends a stage's tries

## Status

Accepted. No schema change, no migration, no spec, plan or contract digest change. Guardian,
control and executor restart. Batch 1212 deploy order: restart the control service first, then the executor, then the guardian last. This is the batch 1212 order for ADRs 0298 and 0299 (startwatch-1212). It is safe for this ADR: (a) a new executor with an old control would file a `provider_unreadable` deferral lease lapse as not a queue wait, so control must restart before the executor; and (b) an old executor ignores the guardian's new `provider_reads` block, so the guardian may restart last. (This replaces the earlier guardian-first note, which was safe for the capacity answer alone but not once ADR 0299 is in the same batch.)

Amended by [ADR 0309](0309-orphan-name-read-is-not-read-health.md): the reserved-name read of a
never-bound recovering frame is tried once per pass and no longer moves the read record.

## Context

On 2026-12-12 from about 15:20Z, and severely 16:00-17:08Z, Salad's management API stopped
answering inside the guardian's 2 s read limit. Every new launch was refused before anything was
sent (`read_timeout`, `rate_unknown`, `custody_unready`), and each refusal was unwound as
`infra_salad_create_not_sent` and then `t1_salad_unclaimed`, spending a stage's infrastructure
retries in minutes. Three campaign losses (a/s0 #2, at/s0 #2, st stage 77b7cc8f) came from it.
The existing waits for "nothing was sent" (guardian frame fence full, guardian busy, executor
queue full) did not cover a provider read outage.

## Decision

1. **Guardian read record.** The guardian keeps a service-level record of its Salad reads in
   memory: the time of the last exact success, consecutive failures and failure times in the last
   120 s. It is moved inside `_retrying_read`, on every attempt (success, failure, retry). The
   read-only `open_frames` answer gains an additive `provider_reads` block.
2. **Executor gate.** Before committing an attempt (`_guardian_has_room`, after the frame-limit
   check), the executor defers with the token `provider_unreadable` when the block shows a failure
   inside the window and either 2+ consecutive failures or no exact success in the last 30 s.
   Nothing is marked, as with `guardian_capacity_unreadable`. A malformed block defers; a missing
   block (older guardian) checks nothing. The trusted client returns the answer as a
   `CapacityAnswer` pair, so every existing `count, limit = answer` caller is unchanged.
3. **Queue wait.** `provider_unreadable` is in `QUEUE_WAIT_DEFERRALS`: a lease that lapses
   while the route is deferred is released as a queue wait under the existing 4-hour hold.
4. **Pre-create race.** In `dispatch_create`, a run that gives up on a transient provider read
   failure (timeout, stale preflight) or on the guardian's `rate_unreadable` at the reserve, with
   no create or start effect, records `create_preflight_refusal: "provider_unreadable"`. Read
   timeouts keep their existing bounded retry. `rate_unreadable` is **not** retried there: the
   guardian already retried the read within its bounded window, and the wait happens in control
   instead, with a new attempt and a new reservation.

   **Only a transient cause is a wait (review amendment).** The reserve's fresh rate read gives up
   with `rate_unknown` for every cause: a timeout or `provider_unknown` the bounded read retry
   could not outlast, but also a credential refusal, a stale or mismatched observation, or any
   other deterministic failure. The guardian now carries the cause as a separate closed code:
   when the read retry marked its last failure transient (`transient_read`), the reserve answers
   `rate_unreadable` (`reserve_rate_refusal`); every other cause, and an unmarked error, still
   answers `rate_unknown`. Control stamps `provider_unreadable` only on `rate_unreadable`, so a
   revoked credential ends the attempt at once with today's never-sent classification instead of
   being requeued for up to 60 minutes. A separate code, not an extra reply field, because the
   trusted client treats any reply with keys other than `error` and `code` as `internal`.
   Mixed versions: an older guardian answers `rate_unknown` for every cause, and newer control
   treats it as deterministic (fail closed: no wait, ordinary never-sent handling). A newer
   guardian with older control: `rate_unreadable` is an unknown code there, final, with no
   refusal stamp (the same never-sent handling); its driver cancel cause is no longer `budget`
   until control is restarted, which newer control restores (`_budget_code` accepts both). The
   heartbeat, bind and begin-once paths (`_budget`) are unchanged and still answer and fence on
   `rate_unknown`.
5. **Control.** `PROVIDER_UNREADABLE_BEFORE_CREATE` joins `CREATE_DEFERRALS`. Unlike the two
   existing deferrals it is bounded by time: it is requeued `not_started` while the stage's first
   such release is less than 60 minutes old (an unreadable timestamp closes the window), and the
   next placement is held 1, 3, then 10 minutes from the latest such release
   (`campaign_startup_retry.backoff_seconds`). Past 60 minutes the ordinary never-sent handling
   applies unchanged. The 5 attempt-number cap per stage still ends a stage.

## Safety

- The gate only defers. An unreadable or malformed block defers; aged-out failures release the
  gate so an idle guardian never holds launches forever.
- The never-sent proof (`_never_sent`, `launch_effects`) is unchanged: with any create or start
  effect nothing here applies.
- Every requeue is released at 0 on the existing no-claim proof; each new attempt takes its own
  grant and guardian hold. No read limit, freshness bound, fence or money cap changes.

## Not done (follow-ups)

- **Idle probe.** The brief asked an idle guardian (no successful read in 30 s) to make one cheap
  `quotas` read when capacity is asked. Guardian reads go through per-route transports bound to a
  proposal's selection; an idle probe needs an organisation-level transport. Instead, failures
  age out of the 120 s window, so an idle guardian answers "no recent failure" and the gate
  passes; the reserve's own rate read then re-tests the provider.
- **`custody_unready` from a loop-side rate fence.** A reserve answering `custody_unready`
  because the guardian loop fenced the frame on a rate read (route c582f3ff) is still ordinary
  never-sent; telling it apart needs the guardian status's recorded stop cause in
  `dispatch_create`.
- **Report wording** in `campaign_report.py` for the new class.
