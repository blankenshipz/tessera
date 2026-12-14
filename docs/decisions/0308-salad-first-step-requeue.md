# ADR 0308: An opt-in, time-bounded requeue for a campaign's lost first steps

## Status

Accepted. Default off. No schema change, no migration, no spec, plan or contract digest change.
Control restart only. A new optional operator key in the campaign-providers file,
`salad_first_step_requeue_minutes` (absent or null: off; a non-bool integer from 10 to 120).
With the key absent, control decides every stage exactly as before.

## Context

A campaign's first two steps (the availability check and the prepare step) have no protection
beyond their own retry pools. When such a step loses its last infrastructure or startup retry to
a provider-side failure (a silent start, a move before custody, an exit before custody whose
stop cause lost a race), the whole campaign fails before any science ran. Several seeds were lost
this way on 2026-12-13. ADR 0298 already made one kind of pre-create loss (a Salad read outage)
a wait bounded by time, with the 1, 3, 10-minute backoff.

## Decision

1. **Operator key.** `salad_first_step_requeue_minutes` in the campaign-providers file, read
   through the Salad provider module's validators (and `ProvidersFile`) at load: absent or null
   is off, a non-bool integer from 10 to 120 is the window, anything else refuses the file. The
   Salad provider carries it as `first_step_requeue_minutes`; the runner reads it from the
   stage's provider and treats anything but a positive integer as off.
2. **When it applies.** Only where the runner would otherwise fail the stage because its own
   pool is spent: a `failed_permanent` attempt under an infrastructure class (`infra_*` or
   `salad_interrupted`, which the provider only files as permanent once `retry.infra_retries`
   is used), or a startup-pool class (`provider_reallocated_before_custody`,
   `infra_salad_exit_before_custody`, and since [ADR 0303](0303-salad-start-classification-closes-races.md)
   `infra_salad_startup_no_work`) past `retry.startup_pool`. And only when the stage holds
   no sealed holdout, the campaign is not stopping, the stage is below the 5 attempt-number cap,
   and no stage other than this one and its own (transitive) inputs has any attempt: no later
   stage ran. Every other class (an exit-1 crash, an undeclared exit, a task failure) is decided
   as before.
3. **Window and backoff.** The first requeue of a stage opens its window at that failure's end;
   a later loss is requeued only while the window is younger than the configured minutes (an
   unreadable start closes it). The next attempt is placed no earlier than 1, 3, then 10 minutes
   after the failure's end (`campaign_startup_retry.backoff_seconds`), as ADR 0298 does.
4. **Record.** Each decision is one `campaign.first_step_requeued` event (match: attempt_id)
   with the failure class, its end, the window start, the requeue number and the due time. It
   is recorded when decided, so a restart reads it back and never re-decides it. A loss past the
   window records `campaign.first_step_requeue_ended` and the stage fails as before; a campaign
   that began stopping before the requeued attempt was placed records
   `campaign.first_step_requeue_cancelled`.
5. **Status.** The campaign report adds `first_step_requeues` and a note to a stage that was
   requeued (absent otherwise), and `tessera status` adds a "requeued first steps" line.

## Safety

- Default off: the key is new and absent from every shipped file.
- Each requeued attempt takes its own grant and hold under the campaign's existing budget cap
  and the stage's task budget; no cap, width, frame count or settlement changes. The 5
  attempt-number cap per stage still ends the stage, whichever comes first.
- This adds held attempts per stage (a spend bound). Pre-claim attempts usually cost 0-2 cents
  because Salad bills only running time, but an attempt that ran can be billed up to its hold.
- The failed attempt keeps its real class and detail; nothing relabels evidence.

## Not done

- Exit-1 crashes that the recorded facts do not class as startup failures stay permanent.
- A stage's task budget was approved over `retry.hold_attempts`; once requeued attempts use it
  up, the next reservation is refused by the existing budget check rather than this rule.
