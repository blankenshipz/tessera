# ADR 0260: A verified run's own outputs are not late because its own completion stop fenced its grant; the owner can re-judge stored rows

## Status

Accepted. No schema change and no migration. Amends [ADR 0086](0086-hold-an-exited-attempt-until-its-output-registers.md)
(the not-late rule for an exited run's outputs), [ADR 0075](0075-executor-worker-credential-cancels-own-route.md) (the executor's worker cancel of its
own route, and its completion-cancel amendment) and
[ADR 0257](0257-stopped-route-ends-promptly-fenced-lease-stops-renewing.md) (a fenced lease
stops renewing), and amends [ADR 0259](0259-paused-finished-attempt-settles.md) (a late output stays held). Ships with ADR 0259, whose derive
classification is safe only with this rule. No fence, lease, custody, budget or evidence rule
is weakened. The grant is still fenced by the run's own stop, and a late output is still never
evidence. This ADR only defines, from control's own records, when an output is not late.

## Context

Three verified Salad segment-1 runs finished `ok` with an output manifest. All 12 stored
outputs, including each `metrics.json`, had `late=1`. `_read_retained_output` refused them,
and the derive intents stayed held.

**What fenced the grant.** On every run the live check's stop tail
(`salad_live_check._drive`, its `finally`) calls `SaladLiveSession.cancel`. That calls
`RemoteExecutionStore.worker_cancel`, then `_request_stop`, then
`ExecutionStore._request_grant_cancellation`. The grant moves to `cancel_requested` at a new
epoch, and an `execution.grant_cancel_requested` event is written by the executor's worker
principal. After a clean run the receipt names that stop `cancel_cause.class =
"execution_complete"`. This is the normal end of every run, not a campaign pause and not a
provider move.

The journal line `running_lease_fenced <attempt> Conflict` comes from
`SaladCampaignExecutor._renew_running`, or from the keepalive snapshot. It is the next renewal's
`LeaseFenced("Execution grant is not active for lease authority.")`, which
`ExecutionStore._active_worker_grant` raises once the grant is no longer active. ADR 0257 only
named that refusal and stopped repeating it. Before ADR 0257 the same refusal was noted every
pass as `running_lease_renewal_refused`.

**Why the outputs were late.** Custody seals only after the exact group is stopped, and the
executor imports and uploads only on `stop_confirmed`
(`campaign_salad_executor._finish`, then `_import_and_upload`). So the upload always comes after
the fence; in production it came about three minutes later. `ArtifactStore._late` judges each
file at upload. It sees `grant.status != "active"` and a moved grant epoch, so it marks every
file and the manifest late. `_exited_inside_grant` excuses only an expiry, never a fence.

**Pre-existing defect, not an ADR 0257 regression: the Dec 3 queue-459 canary shows
the same order.** The 459 canary (a resume canary of `lr2e-3-w128b2`, segment 1, attempt 5) ran
on 3 Dec on garage main 71114e2c, before ADR 0253 and before ADR 0257 (shipped
4 Dec on 8f7ed589). The recorded evidence:

- The ADR 0257 lane brief, Incident B ("459 canary, a different arm, attempt 5"): `02:05:16` the
  container is observed `stopped` by itself with no reallocation; `02:05:25` the child's stop
  effect fences the grant; `02:05:27`–`02:06:12` five `running_lease_renewal_refused` Conflict
  lines; `02:06:30` `outcome_recorded manifest`. The attempt failed `metrics_incomplete`. The
  brief rules out the lease (it was healthy; the post-stop Conflicts were cosmetic).
- The queue-466 reply (re-measure on 60051bd6, which has ADR 0253 but not ADR 0257): the
  re-measure was refused `409 "Output has no eligible active retained placement."`; the
  `metrics.json` artifact and its manifest are both `late: true`; it was uploaded at
  `02:06:29Z`, after renewals were refused from `02:05:27Z`. The 466 brief records the stage
  stop reason `stage_failed:...seg1:metrics_incomplete` (attempt 5 `failed_permanent`).

So on 459 the order was the same as on 4 Dec: stop, then fence (`02:05:25`), then upload about
64 s later (`02:06:29`), marked late, and refused at derive. The 466 reply attributes the
lateness to the lease's hard expiry; the refusals it cites start 2 s after the fence, which the
ADR 0257 lane brief traces to the run's own stop, so the fence is the cause. The only difference on
4 Dec is the journal name of the refusal (ADR 0257 renamed `running_lease_renewal_refused` to
`running_lease_fenced` and stopped repeating it) and a longer stop-to-upload gap (about three
minutes). Replaying the executor's real order on 71114e2c, 60051bd6 and 8f7ed589 gives late
outputs on all three: on 71114e2c the derive fails and the stage ends `metrics_incomplete`
(the 459 outcome); from ADR 0253 the derive is held (the 4 Dec outcome). The fixture's
`run_to_outcome` uploads before the stop and without the driver's cancel, which is why no test
caught it. A campaign pause plays no part.

## Decision

1. **The rule `completion-output-on-time-v1`** (`completion_output_lateness.assess_operation`)
   is a pure read of control records. A stored late output of one operation, and its manifest,
   is on time when every guard below holds.
   - `campaign_completion_cancel.completion_evidence` holds:
     - the receipt is a verified pass, and its cancel cause is the closed `execution_complete`
       token;
     - the route's stop was its own dispatcher worker's, the provider confirmed that exact
       group stopped, and the route was never moved;
     - the grant has exactly one cancel transition, and it was that worker's. A user, operator,
       campaign, deadline or revoke cancel never qualifies;
     - the manifest belongs to the operation, is not partial, lists exactly the receipt's
       outputs, and is custody-released `retain_quarantined` at its digest.
   - The run positively ended clean (`clean_exit_refusal`). The executor's recorded
     guardian final is present and readable, `stopped` with `exact_terminal_and_sealed`
     (the provider confirmed the exact group stopped and custody sealed), with no orphan,
     allocation change or escalation, and none of the records of a failed, cut, moved,
     safety-stopped or never-started run. Every exit code control holds for the operation
     (the guardian's start-events record, the worker's exit reports, a run receipt) is 0. A
     missing final refuses (`guardian_final_missing`), and so does a platform kill or stop
     first, such as `[137, ...]` (`exit_not_clean`). Salad records no literal exit code 0
     for a normal completion, because the guardian stops the group as soon as every
     approved output is retained; the rule never infers one.
   - The fence was recorded no later than the grant's expiry and the lease's last renewed
     expiry, and it moved the grant to a later epoch than the lease's own.
   - Control holds the lease's confirmed exit, and the provider-observed exit time it names
     is at or before `min(grant expiry, lease expiry)` and not after the report's own record
     time (`exit_outside_grant_window`). The report's record time is not used for this bound:
     in production order it is written after the uploads, so it trails the lease's soft
     expiry that the fence froze.
   - In production order (fence, provider-confirmed stop, upload, exit report) each late file
     registered at or after the fence (`registered_before_fence`) and within
     `MAX_EXTENDED_HOLD_SECONDS` of the exit (the ADR 0064 hold). If the exit was reported
     before the upload, the file also registered within `OUTPUT_REGISTRATION_GRACE_SECONDS`
     of that report. The grace is an extra limit, never the reason a file is on time.
   - Each file belongs to the lease: same grant, lease, epoch, operation and worker. It is
     listed in the manifest at its sha256 and size.
   - The task is still the granted one: same revision and plan, still approved.

   If any guard fails, the flag stays as it is and the rule reports a closed refusal code.
   Stored data that does not parse is the refusal `stored_record_unreadable`, never an
   exception, so the resolution transaction that applies the rule is never aborted by it.

2. **Applied automatically** (`rejudge_operation`, inside the caller's transaction). The rule
   clears `late` from 1 to 0 on each file that qualifies and on the manifest. It writes one
   `artifact.late_rejudged` event naming the rule, the cause, the manifest, the cleared files,
   the fence and exit times, and the receipt digest. It grants, leases, starts and settles
   nothing. It is idempotent. Control runs it when:
   - **it accepts the run's success** (`record_admitted_resolution`, cause `resolve`). This
     happens after custody release and before `link_artifacts`, so a normal completion's
     outputs and metrics file are eligible when they are linked and measured.
   - **a derive meets a still-late output** of the attempt's own operation (cause `derive`).
     This covers runs resolved before the rule existed. If the rule refuses, the derive
     raises `RETAINED_OUTPUT_LATE`, which stays a bookkeeping hold (amending ADR 0259): past
     the automatic bound it shows as `bookkeeping_needs_operator:derive_measurement` in stage
     status, and it is never recorded as not recorded or settled `metrics_incomplete`.

3. **The owner's re-judge** applies the rule to rows that were stored late before this ADR.
   - CLI: `tessera campaign rejudge-late-outputs --campaign-id <id> [--campaign-id …]
     [--reason …] [--dry-run] --owner-header <file> [--control-url <origin>]`. The
     `--control-url` default is `http://127.0.0.1:8765`, the same port as the README's local
     `tessera serve --port 8765`; against a control plane listening elsewhere (for example
     `:8000`) pass `--control-url` explicitly.
   - HTTP: `GET /campaigns/{id}/late-outputs` is a read-only dry run. It reports each Salad
     attempt's verdict (`would_rejudge`, `on_time`, `refused` with its code, or
     `no_operation`), each file's `late` flag, and the counts.
   - HTTP: `POST /campaigns/{id}/rejudge-late-outputs` takes the body `{reason, dry_run}` and
     needs an `Idempotency-Key`. It is idempotent and writes one
     `campaign.late_outputs_rejudged` audit event per real call, plus the per-operation event.
   - Only the owner's control credential may call it. A worker, a service principal or a
     scoped agent is refused.
   - It accepts any campaign status, including a paused running campaign. It changes only
     `late` flags: no campaign, stage, attempt, intent, hold, grant or lease row.

4. **The fence is kept.** It still moves the grant and its operation to `cancel_requested`
   and bumps the epoch on the run's own stop, so lease renewal still ends (ADR 0257), and a
   moved or stopped route still ends promptly. Holding the fence until the upload was
   rejected: it would leave a stopped run's grant active, renewable and unfenced on the
   worker's own word. Instead, custody's own proofs decide: the outputs were sealed only after
   the provider-confirmed stop of the exact group, and they are hash-checked against the
   receipt and manifest. Control can then recognise those outputs as the run's own.

## Consequences

- A normal Salad completion measures and settles again, paused or not. The pause still only
  holds back new reservations, so a later stage stays `pending`.
- A real cancel, a moved route, a failed, killed or nonzero-exit run, a run with no recorded
  guardian final, a partial manifest, a fence or exit after expiry, or an upload before the
  fence or outside the hold is never re-judged. Its late output stays held and visible.
- The existing late rows are judged by the owner's dry run first; it reports each row's
  verdict or closed refusal and writes nothing. This ADR gives no other operator instruction
  for them.
- Not deployed. Deploy only in a drain window with no live campaign and no held lease.

## Needs a migration (follow-up)

None.
