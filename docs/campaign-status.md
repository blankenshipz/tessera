# Campaign status in plain English

`tessera campaign status` answers three questions about a campaign: what state it is in, why, and
what to do next. It only reads. It never approves, resumes, cancels, reconciles or re-runs
anything; it names the command and a person decides.

```sh
tessera campaign status --owner-header FILE --campaign-id cmp_example
tessera campaign status --owner-header FILE --project-id project_example
```

The first form explains one campaign, stage by stage. The second prints one line per campaign of a
project, newest first; `--offset` (default 0) and `--limit` (default 50, at most 200) choose the
page. Give exactly one of `--campaign-id` and `--project-id`.

A summary looks like this (synthetic ids):

<!-- status-guide:begin example -->
```text
Campaign cmp_example  BLOCKED  (revision 14, as of 2026-01-02T10:02:11Z)
  Cannot continue without an operator.
  Budget: $0.25 settled, $1.00 held, cap $5.00.
Needs you:
  - train: Attempt 2 has an unknown outcome.
Next steps:
  - Check which unknown attempts can be released at no charge (changes nothing):
    tessera campaign reconcile-unclaimed-attempts --campaign-id cmp_example --dry-run
  - If it lists one as reconcilable, run it again without --dry-run.
  - If it refuses, check the attempt's grant (settles nothing):
    tessera campaign reconcile-retryable --grant-id <grant-id> --expected-revision \
        <grant-revision> --idempotency-key <new-key> --dry-run
  - Or give up on the campaign:
    tessera campaign cancel --campaign-id cmp_example --expected-revision 14 --reason "..." \
        --idempotency-key <new-key>
Stages (0 of 2 finished):
  train  blocked_unknown  Attempt 2: the outcome is unknown: it is not known what happened to the
                          run or what it cost (observed_unknown).
  eval   pending          Waits for train.
Add --owner-header <file> to each command.
Full record: tessera campaign get --campaign-id cmp_example
```
<!-- status-guide:end -->

A long command is continued with a backslash, so it can be copied as it is. Replace what is in
`<...>` and the `"..."` of a reason, and add `--owner-header`.

## What is printed where

| stream | content |
|---|---|
| stdout | one line of JSON, as the control API answered: the stage status of the campaign, or the project's campaign list (the same as `tessera campaign list`) |
| stderr | the summary, as chosen with `--summary` |

| `--summary` | stderr |
|---|---|
| `text` (default) | the plain-English summary |
| `json` | the same summary as one line of JSON |
| `none` | nothing |

So a script and a person can use the same command:

```sh
# Only the summary.
tessera campaign status --owner-header FILE --campaign-id cmp_example >/dev/null
# Only the API's JSON.
tessera campaign status --owner-header FILE --campaign-id cmp_example --summary none | jq .status
# Both, each in its own file.
tessera campaign status --owner-header FILE --campaign-id cmp_example --summary json \
  >stages.json 2>summary.json
```

The JSON summary of one campaign has the keys `campaign_id`, `status`, `state`, `revision`,
`as_of`, `headline`, `reasons`, `next_steps`, `needs_you`, `stages` and `budget`. With
`--project-id` it has one key, `campaigns`: a list of `campaign_id`, `status`, `state`, `revision`,
`headline` and `next_steps`.

When the campaign or the project cannot be read, stderr holds at most a one-line hint instead of
the summary, also with `--summary json`. If the summary itself cannot be made, or one of its reads
fails, stderr has one line instead: `status summary unavailable (<kind>)`. The read for stdout is
still made, and it alone decides stdout and the exit code. So stderr is not always a summary, even
when the exit code is 0: check for that line before you parse it.

## Exit codes

| code | meaning |
|---|---|
| 0 | the read was answered, whatever state the campaign is in |
| 1 | the read was refused (stdout holds the `status` and `body` of the answer), or the control service could not be reached (the last line of stderr holds the error as JSON, stdout is empty) |
| 2 | the arguments are wrong; nothing was read |

A blocked or failed campaign still gives 0. To act on the state in a script, read `state` in the
JSON summary.

## What it reads

With a summary, `--campaign-id` makes up to three reads: the campaign, its stage status, and the
stage status again for stdout. `--project-id` makes two. With `--summary none` there is one read.
All are `GET` requests and carry no automation label or idempotency key.

Because the summary and stdout come from separate reads, they can be a moment apart. The summary's
first line gives the campaign's revision and the time of the stage status it used. If the stage
status cannot be read, the summary is made from the campaign alone and has no time.

The project page does not carry pauses, reviews or the waits of single stages. A paused campaign is
shown there as running; read it with `--campaign-id`.

## States

`state` is the short answer; `status` is the server's own code, which stays the record.

| state | meaning |
|---|---|
| `needs_you` | a person must decide or fix something |
| `waiting` | it goes on by itself when what it waits for is there |
| `running` | work is under way |
| `paused` | a person or an agent paused it; no new stage starts |
| `blocked` | it cannot go on without an operator |
| `stopping` | what is in flight is being ended and settled |
| `succeeded` | finished, every stage succeeded |
| `failed` | finished or refused, and it did not succeed |
| `stopped` | ended before everything ran |
| `cancelled` | cancelled |
| `unknown` | this version does not know the code; read the full record |

The tables give the usual next step of each code. The summary leaves out a command that the server
would refuse: see [When a step is left out](#when-a-step-is-left-out).

In the tables below, a next step names its command only. The options are in
[Commands](#commands), and the summary fills in the values it knows.

### Campaign status

<!-- status-guide:begin campaign-status -->
| code | state | meaning | next step |
|---|---|---|---|
| `submitted` | `needs_you` | Submitted and waiting for a person to approve its spec. | Read the spec, then approve it (its --help lists the review options): `tessera campaign approve`. |
| `running` | `running` | Running. | Nothing to do. Details: `tessera campaign logs`. |
| `paused_delegation_lapsed` | `needs_you` | Paused because the approval or delegation behind it lapsed. | Approve it again: `tessera campaign approve`. |
| `stopping` | `stopping` | Stopping: attempts in flight are being ended and settled. | Nothing to do; check again shortly. |
| `cancel_requested` | `stopping` | Cancel requested: attempts in flight are being ended and settled. | Nothing to do; check again shortly. |
| `blocked` | `blocked` | Cannot continue without an operator. | Read what happened: `tessera campaign logs`. [Settle the unknown outcome](#settle-an-unknown-outcome). Or give up on the campaign: `tessera campaign cancel`. |
| `succeeded` | `succeeded` | Finished: every stage succeeded. | Read the results: `tessera campaign results`. Read the write-up: `tessera campaign report`. |
| `failed` | `failed` | Finished with failures. | Read what happened: `tessera campaign logs`. Re-run the stages that did not succeed (a person approves it): `tessera campaign rerun`. |
| `stopped` | `stopped` | Stopped before every stage ran. | Read what finished: `tessera campaign results`. To continue, re-run the stages that did not succeed (a person approves it): `tessera campaign rerun`. |
| `cancelled` | `cancelled` | Cancelled. | Read the full record: `tessera campaign get`. |
<!-- status-guide:end -->

A `running` campaign is described more exactly when more is known:

- **Paused.** Attempts that already run continue, and no new stage starts. The next step is
  `tessera campaign resume`.
- **Needs you.** One or more stages wait for a person: see [What needs a person](#what-needs-a-person).
- **Waiting.** It is approved and its spec sets a start time that has not come. There is nothing to
  do unless it should not start.
- **Ending.** A stop reason is already recorded. No new work starts, and what is in flight is being
  finished.

`tessera campaign resume` lifts a pause only. It does not lift a block: the server refuses it. A
block caused by an unknown attempt lifts once the attempt is settled, one caused by a runner error
needs a new approval, and one caused by a budget overrun can only be cancelled.

A cancel that does not finish may need a new approval. If the credential of the person who approved
the campaign was revoked, the control service may no longer be allowed to end or settle what is in
flight. The summary cannot see this and still says that there is nothing to do. A person then
approves the campaign again with `tessera campaign approve`; the cancel goes on, and the campaign
does not start again.

### Stage status

<!-- status-guide:begin stage-status -->
| code | state | meaning | next step |
|---|---|---|---|
| `pending` | `waiting` | Has not started. | Nothing to do. |
| `preparing` | `running` | Is being prepared. | Nothing to do. |
| `running` | `running` | Is running. | Nothing to do. |
| `succeeded` | `succeeded` | Succeeded. | Nothing to do. |
| `failed` | `failed` | Failed. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `refused_budget` | `failed` | Was refused before it started: the budget did not allow it. | Once the campaign has finished, re-run it within what is left of the cap: `tessera campaign rerun`. |
| `blocked_unknown` | `blocked` | Is held: the outcome of its latest attempt is unknown. | [Settle the unknown outcome](#settle-an-unknown-outcome). |
| `cancelled` | `cancelled` | Was cancelled. | Nothing to do. |
| `skipped` | `stopped` | Was not run: something before it did not succeed, or the run ended. | Nothing to do. |
<!-- status-guide:end -->

A pending stage that reads another stage's output is shown as `Waits for` that stage.

### Attempt status

An attempt is one run of a stage. While a stage is not finished, the summary shows its latest
attempt.

<!-- status-guide:begin attempt-status -->
| code | state | meaning | next step |
|---|---|---|---|
| `reserved` | `waiting` | Budget is held; it has not been given a place to run. | Nothing to do. |
| `granted` | `waiting` | Allowed to run; not admitted yet. | Nothing to do. |
| `admitted` | `running` | Admitted; not yet confirmed running. | Nothing to do. |
| `running` | `running` | Running. | Nothing to do. |
| `exited` | `running` | The program ended; its outputs are being collected. | Nothing to do. |
| `collected` | `running` | Outputs are collected; the result is being recorded. | Nothing to do. |
| `resolved` | `running` | The result is recorded; metrics are being read. | Nothing to do. |
| `measured` | `running` | Metrics are recorded; the cost is being settled. | Nothing to do. |
| `reconciled` | `running` | The cost is settled; the record is being closed. | Nothing to do. |
| `succeeded` | `succeeded` | Succeeded. | Nothing to do. |
| `failed_transient` | `failed` | Failed in a way the retry policy may retry. | Read what happened: `tessera campaign logs`. |
| `failed_permanent` | `failed` | Failed and will not be retried. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `unknown` | `blocked` | Outcome unknown. | [Settle the unknown outcome](#settle-an-unknown-outcome). |
| `refused_budget` | `failed` | Refused before it started: the budget did not allow it. | Once the campaign has finished, re-run it within what is left of the cap: `tessera campaign rerun`. |
| `cancelled` | `cancelled` | Cancelled. | Nothing to do. |
<!-- status-guide:end -->

## What needs a person

These are listed under `Needs you`. An attempt with an unknown outcome, a held record-keeping step
and a stage held by an operator setting are listed there too.

<!-- status-guide:begin needs-you -->
| code | state | meaning | next step |
|---|---|---|---|
| `campaign_approval` | `needs_you` | The campaign's spec waits for a person's approval. | Read the spec, then approve it (its --help lists the review options): `tessera campaign approve`. |
| `campaign_reapproval` | `needs_you` | The campaign's approval lapsed and waits for a person to approve again. | Approve it again: `tessera campaign approve`. |
| `salad_review` | `needs_you` | An attempt waits for a person's review before it may run. | Decide it where you review Tessera decisions; see pending_human_approval in the full record. |
| `source_assessment` | `needs_you` | The stage waits for a person to assess its study source. | Assess the source where you review Tessera sources; see pending_human_approval in the full record. |
<!-- status-guide:end -->

No `tessera campaign` command decides a review or assesses a source. The full record
(`tessera campaign get`) names each one under `pending_human_approval`.

## Why a stage waits

The server records each wait but not its end. The summary therefore says `Last recorded wait`, and
only while the stage has nothing in flight: the wait may already be over. The last two codes are
different. They are read from the holds that are open now, and shown as `Held`.

<!-- status-guide:begin stage-waits -->
| code | state | meaning | next step |
|---|---|---|---|
| `paused` | `paused` | The campaign is paused. | Lift the pause: `tessera campaign resume`. |
| `concurrency` | `waiting` | The campaign's limit on stages at once is reached. | Nothing to do, or read the limits: `tessera campaign limits`. |
| `parallel` | `waiting` | The spec's limit on parallel stages is reached. | Nothing to do, or read the limits: `tessera campaign limits`. |
| `limits` | `waiting` | The project's limits are reached and it is in line. | Nothing to do, or read the limits: `tessera campaign limits`. |
| `slot` | `waiting` | No provider slot is free, or the provider's capacity report is old. | Wait for a slot; if this lasts, check that the provider's executor service is running. Read the limits: `tessera campaign limits`. |
| `placement` | `waiting` | No approved provider can take it now. | Check the provider configuration; see placement in the full record: `tessera campaign get`. |
| `exposure` | `waiting` | The cost of an earlier attempt is not settled, so no new budget can be held. | Wait for that attempt to settle; if its outcome is unknown, reconcile it. |
| `release` | `waiting` | A data release it needs is still in use or was refused. | Nothing to do; it is tried again on each pass. |
| `operator_config_stale` | `needs_you` | An operator config file changed or cannot be read. | Restore the file named in operator_holds, or restart the control service to apply it. |
| `credential_version_mismatch` | `needs_you` | The profile names another credential version than the enrolled one. | Set the profile's credential_version to the enrolled version, then restart the control service. |
<!-- status-guide:end -->

## Settle an unknown outcome

An unknown outcome means just that: the run may or may not have happened, and it may have cost
money. The summary never calls it failed or succeeded. Settle it before you run the stage again:

<!-- status-guide:begin settle -->
1. Check which unknown attempts can be released at no charge (changes nothing): `tessera campaign reconcile-unclaimed-attempts --campaign-id <campaign-id> --dry-run`
2. If it lists one as reconcilable, run it again without --dry-run.
3. If it refuses, check the attempt's grant (settles nothing): `tessera campaign reconcile-retryable --grant-id <grant-id> --expected-revision <grant-revision> --idempotency-key <new-key> --dry-run`
<!-- status-guide:end -->

Both commands can refuse. A refusal settles nothing and says why.

`reconcile-retryable` is for Salad attempts only. `<grant-id>` is the attempt's `grant_id` under
`attempts` in `tessera campaign get`, and `<grant-revision>` is the `revision` that
`GET /execution-grants/{grant_id}` answers. Its dry run settles nothing, but it reads the provider
and uses up its idempotency key: give the real call a new one.

Both commands refuse an attempt that did not run on Salad, and one that has ended but is not
settled. The summary then points here instead of naming them. The owner's route for the grant is
`POST /execution-grants/{grant_id}/reconcile`, which no `tessera campaign` command calls. It takes
the grant's revision and the cost to settle, and it is refused until the end of the run is
confirmed: see [execution admission](execution-admission.md).

Once the grant is reconciled there is nothing more to do: the control service settles the attempt,
and the summary says so until it has.

A campaign can finish, most often by a cancel, while an attempt's outcome is still unknown. The
attempt's budget then stays held, and the summary still lists it under `Needs you`. The server
refuses `reconcile-unclaimed-attempts` for a finished campaign, so the summary gives only the step
for the attempt's grant. Once the attempt is settled it is no longer listed, although its stage
keeps the status `blocked_unknown`.

## Why an attempt failed

The code is the attempt's `failure_class`. It is shown in parentheses after the sentence, so you
can search for it. A code that ends in `_` stands for every class that starts with it and has no
row of its own.

The retry policy can run a stage again by itself after some of these. The next steps are for a
stage that has failed for good. In a finished campaign the summary says `Re-run the stages that did
not succeed` in place of `Once the campaign has finished, re-run it`.

<!-- status-guide:begin failures -->
| code | state | meaning | next step |
|---|---|---|---|
| `cancelled` | `cancelled` | Cancelled. | Nothing to do. |
| `t2_declared_exit_code`, `undeclared_exit_code`, `salad_container_exited_nonzero`, `salad_workload_exit_nonzero` | `failed` | The stage's own program exited with an error. | Read what happened: `tessera campaign logs`. Fix the cause; if the spec changes, submit it as a new campaign: `tessera campaign submit`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `metrics_incomplete` | `failed` | It ran cleanly, but a required metric is missing or out of range, or it did not complete. | Read what happened: `tessera campaign logs`. If the stored metrics file is right, read it again: `tessera campaign re-measure`. Otherwise fix the metrics output. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `budget_refused`, `refused_budget` | `failed` | Refused before it started: it would have gone over the budget cap. | Once the campaign has finished, re-run it within what is left of the original cap (a person approves it): `tessera campaign rerun`. For a larger cap, submit a new campaign: `tessera campaign submit`. |
| `exposure_unknown` | `failed` | Refused before it started: an earlier cost on the same budget was not settled then. | Make sure that earlier attempt is settled. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `holdout_already_claimed`, `sealed_partition` | `failed` | Refused by a data-protection rule: the held-out data was already used or is sealed. | The same spec will be refused again. Use other held-out data in the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `egress_violation` | `failed` | Its reported network use went outside what the spec allows, so its result was refused. | Read what happened: `tessera campaign logs`. Do not re-run it unchanged. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `public_fetch_unreported`, `quarantine_failed` | `failed` | The run ended, but its outputs or its report of fetched public files could not be recorded safely; the record does not blame the stage's program. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `observed_unknown` | `blocked` | The outcome is unknown: it is not known what happened to the run or what it cost. | Do not re-run it until it is settled. [Settle the unknown outcome](#settle-an-unknown-outcome). |
| `exit_confirmed_unresolved`, `exited_without_report` | `failed` | The program ended, but its result was never reported or could not be resolved. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `missing_receipt`, `missing_manifest`, `step_refused` | `failed` | The platform could not complete a required record or step for it. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `prestart_no_spend`, `not_started`, `t1_grant_expired_unleased`, `t1_salad_unclaimed` | `failed` | It never started, and nothing was charged. | Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `route_deadline_reached` | `failed` | It was stopped at the run deadline. | Read what happened: `tessera campaign logs`. If it needs longer, allow more time. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `salad_not_passed` | `failed` | The cloud run did not pass its checks; the record does not say where the fault was. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_workload_killed` | `failed` | The program was killed: it ran out of memory, or the cloud machine killed it. | Read what happened: `tessera campaign logs`. If it ran out of memory, give the stage more. Change the spec, then submit it as a new campaign: `tessera campaign submit`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_workload_failed` | `failed` | The stage's program, its install or its outputs failed on the cloud machine. | Read what happened: `tessera campaign logs`. Fix the cause; if the spec changes, submit it as a new campaign: `tessera campaign submit`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_run_timeout` | `failed` | The cloud run reached its time limit. | Read what happened: `tessera campaign logs`. If it needs longer, allow more time. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `salad_runtime_failed` | `failed` | The cloud run could not fetch its input or save its work. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_cost_cap_reached` | `failed` | The cloud run reached its approved cost cap. | Read what happened: `tessera campaign logs`. If it needs more, allow a higher cost. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `salad_total_cap_reached` | `failed` | The cloud spending cap shared by every run was reached. | Ask the operator whether the shared cap has room again. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_allocation_changed` | `failed` | The cloud provider changed the run's machine. | Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_safety_stopped` | `failed` | The cloud safety service stopped the run for its own health, not because of the stage. | Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_start_failed` | `failed` | The cloud machine did not start the run. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_launch_failed` | `failed` | The cloud run failed before or while it was being started. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_create_rejected` | `failed` | The cloud create request was rejected or could not be sent. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_control_cancelled` | `failed` | The platform cancelled the cloud run before it passed. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_stop_cause_unrecorded` | `failed` | The cloud run did not pass, and no cause was recorded. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_conflict` | `failed` | A platform step conflicted with the recorded state. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_forbidden` | `failed` | A platform step was not permitted. | Read what happened: `tessera campaign logs`. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_data_policy` | `failed` | The license or data class did not allow the step. | The same spec will be refused again. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_holdout` | `failed` | The held-out data window was not released for it. | Read what happened: `tessera campaign logs`. Use other held-out data in the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_concurrency` | `failed` | It asked for more concurrency than is allowed. | Ask for less concurrency. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_spec_invalid` | `failed` | Its cloud settings are missing or invalid. | Read what happened: `tessera campaign logs`. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_image_policy` | `failed` | Its image is not on the operator's allowlist. | Use an image that is on the allowlist. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_input_unavailable` | `failed` | A declared input artifact could not be used. | Read what happened: `tessera campaign logs`. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_input_unsupported` | `failed` | Its inputs cannot be run on the chosen provider. | Read what happened: `tessera campaign logs`. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
| `step_refused_output_missing` | `failed` | An earlier stage did not produce an output that it declares. | Read what happened: `tessera campaign logs`. Fix the earlier stage; if the spec changes, submit it as a new campaign: `tessera campaign submit`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_input_changed` | `failed` | An input changed after it was pinned. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_record_missing` | `failed` | A record that the step needs is missing. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_capability` | `failed` | Its approved capability expired or no longer matches. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_release_unavailable` | `failed` | The input release was held by another run or had ended. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_operator_config` | `failed` | The operator's provider configuration did not allow it to run. | Ask the operator to correct the provider configuration. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_lease_fenced` | `failed` | The worker's lease was no longer valid. | Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_service_unavailable` | `failed` | A service that the step needs was unavailable. | Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_request_invalid` | `failed` | The platform built an invalid step request. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_intent_mismatch` | `failed` | The step no longer matched its recorded request. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_settlement` | `failed` | Its cost could not be settled. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `step_refused_unclassified` | `failed` | A platform step was refused for a reason that was not classified. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `observed_class_unrecognized` | `failed` | The provider reported a failure of a kind that the platform does not recognize. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `salad_interrupted`, `provider_reallocated_before_custody`, `start_failure_suspected`, `infra_` | `failed` | The provider or infrastructure failed, not the stage's own program. | Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `infra_resource_limit` | `failed` | The container hit a resource limit. | Read what happened: `tessera campaign logs`. If it happens again, give the stage more resources. Change the spec, then submit it as a new campaign: `tessera campaign submit`. |
<!-- status-guide:end -->

While an attempt's outcome is unknown, the summary gives the meaning and the steps of
`observed_unknown` whatever its code is: `missing_receipt` and `missing_manifest` can stand on an
unknown attempt too.

An attempt can keep the code `observed_unknown` after its outcome is settled. The row above is for
an attempt that is still unknown. Once it is settled, this one applies:

<!-- status-guide:begin failures-settled -->
| code | state | meaning | next step |
|---|---|---|---|
| `observed_unknown` | `failed` | Its outcome was unknown and has since been settled; the attempt is recorded as failed. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
<!-- status-guide:end -->

## Why a campaign stopped

The code is the start of the campaign's `stop_reason`. For `stage_failed:`, the summary also names
the cause when it is known. A campaign that was blocked by `estimated_overrun` or
`settlement_mismatch` keeps that code after the block has lifted; the summary then says only that
it was blocked.

A campaign keeps its first stop reason, so a blocked campaign can show an older one. When no stage
shows an unknown outcome and the reason does not explain the block, the summary says so and points
to the logs. A block after repeated runner errors needs a new approval.

Held-out data can be used once. When a finished campaign has a stage that used its held-out data
and did not succeed, the server refuses a re-run that includes that stage, and a changed spec that
claims the same data again.
With `--campaign-id`, the summary then says to use other held-out data in the spec and submit it as
a new campaign, whatever made the stage fail. It says the same when a stage was refused because its
held-out data was already claimed.

The project page carries neither the record of used held-out data nor the spec. With
`--project-id`, the next steps in the JSON summary can therefore still name a re-run or an approval
that the server refuses. Read the campaign with `--campaign-id` before you act on it.

<!-- status-guide:begin stop-reasons -->
| code | state | meaning | next step |
|---|---|---|---|
| `stage_failed:` | `failed` | Stage `<stage-key>` failed. | Read what happened: `tessera campaign logs`. Once the campaign has finished, re-run it (a person approves it): `tessera campaign rerun`. |
| `stop_rule:` | `stopped` | A stop rule in the spec was met after stage `<stage-key>`. | This is a planned stop. Read what finished: `tessera campaign results`. |
| `budget_refused:` | `stopped` | The budget did not allow stage `<stage-key>` to start. | Once the campaign has finished, re-run it within what is left of the original cap (a person approves it): `tessera campaign rerun`. For a larger cap, submit a new campaign: `tessera campaign submit`. |
| `budget_overrun` | `blocked` | Settled spending went over the campaign's cap. | Only a cancel moves it on: `tessera campaign cancel`. |
| `estimated_overrun`, `settlement_mismatch` | `blocked` | A run's recorded cost does not match what was expected, so its outcome is unknown. | [Settle the unknown outcome](#settle-an-unknown-outcome). Or give up on the campaign: `tessera campaign cancel`. |
| `runner_error:` | `blocked` | The campaign runner kept hitting the same error and stopped trying. | Fix the cause (see the control service's log), then approve it again: `tessera campaign approve`. Or give up on the campaign: `tessera campaign cancel`. |
| `stored_spec_unreadable`, `spec_digest_mismatch` | `blocked` | The stored spec cannot be verified by the running version of the control service. | Fix or roll back the control service; the campaign continues once the spec verifies. Or give up on the campaign: `tessera campaign cancel`. |
| `stage_cancelled` | `stopped` | A stage was cancelled, so the campaign did not run in full. | Read what finished: `tessera campaign results`. To continue, re-run the stages that did not succeed (a person approves it): `tessera campaign rerun`. |
| `cancel:` | `cancelled` | A cancel was requested. | Read the full record: `tessera campaign get`. |
<!-- status-guide:end -->

## When a step is left out

With `--campaign-id`, the summary does not name a command when the record already shows that the
server would refuse it:

| command | not named when | instead |
|---|---|---|
| `re-measure` | the stage, or a stage that reads from it directly or through others, is held-out or sealed; the campaign did not fail by exactly this stage's `metrics_incomplete`; another stage also failed or was cancelled; or its metrics are in more than one file (the command takes one hash) | fix the metrics output |
| `rerun` | the campaign has already been re-run | read the newest re-run: `tessera campaign status` |
| `rerun` | another re-run of the same first campaign is unfinished and holds the budget | wait for that re-run, or cancel it if it is not wanted |
| `rerun` | its held-out data was used; what is left of the original cap does not cover the stages to run again, and no unfinished re-run holds budget; the spec has version 1; or every stage succeeded | submit a new campaign, or read the results |
| `approve` | the approval lapsed and the campaign's deadline, counted from its first approval, has passed | cancel, then submit it again |
| `reconcile-unclaimed-attempts`, `reconcile-retryable` | the attempt did not run on Salad, has already ended, or its grant is already reconciled; or only a cancel can move the campaign on | see [Settle an unknown outcome](#settle-an-unknown-outcome) |

An unfinished re-run counts with its whole cap, so the campaign it was made from usually has no
budget left until it ends. Do not submit the spec again then: the same stages would be paid for
twice. The summary points to the newest re-run whatever its state, also when it re-ran only some of
the stages. The full record (`tessera campaign get`) lists each re-run under `reruns`, with its
`retried_stages`.

If the spec asks for a preflight, or starts later than an approval given now would last, the summary
says so before it names `approve`.

The `--project-id` JSON cannot tell whether a stage is held-out or sealed, because the project page
has no spec. It never names `re-measure`. It cannot tell either whether a campaign was already
re-run or whether another re-run holds the budget, because the page has no `reruns` and no
`rerun_tree`: it can still name `rerun` then. Read the campaign with `--campaign-id` first.

The server checks more than the record shows, so it can still refuse a command that the summary
names: for example, because an earlier output was not released for reuse, the program budget is
used up, or an input is no longer allowed. A refusal changes nothing and says why.

## Why recording a finished run is held

A run can finish while a step that records its result is refused. The control service tries again
by itself first. Only when it has stopped trying does the summary ask you to do something. If the
cause is still there, one more try is refused again.

<!-- status-guide:begin held-codes -->
| code | state | meaning | next step |
|---|---|---|---|
| `stale_revision` | `needs_you` | The record changed while the step was being written. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `no_eligible_retained_placement` | `needs_you` | No stored copy of the output is eligible. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `custody_integrity_failed` | `needs_you` | The stored output failed its integrity check. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `output_not_linked` | `needs_you` | The output is not linked to this attempt. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `value_missing` | `needs_you` | A metric's value could not be read from the output. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `store_busy` | `needs_you` | The control database was busy. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `conflict` | `needs_you` | The step conflicted with the recorded state. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `forbidden` | `needs_you` | The step was not permitted. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `store_error` | `needs_you` | The store refused the step. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
| `refused` | `needs_you` | The step was refused. | Ask for one more try: `tessera campaign replay-bookkeeping`. |
<!-- status-guide:end -->

## Commands

Each command also needs `--owner-header`. A key for `--idempotency-key` is any new value; use the
same one only to repeat the identical request.

<!-- status-guide:begin commands -->
```text
tessera campaign approve --campaign-id <campaign-id> --expected-spec-digest <spec-digest>
tessera campaign cancel --campaign-id <campaign-id> --expected-revision <revision> --reason "..." --idempotency-key <new-key>
tessera campaign get --campaign-id <campaign-id>
tessera campaign limits --campaign-id <campaign-id>
tessera campaign logs --campaign-id <campaign-id>
tessera campaign preflight-spec --campaign-id <campaign-id>
tessera campaign re-measure --campaign-id <campaign-id> --stage-key <stage-key> --attempt <attempt> --artifact-sha256 <sha256> --reason "..." --idempotency-key <new-key>
tessera campaign reconcile-retryable --grant-id <grant-id> --expected-revision <grant-revision> --idempotency-key <new-key> --dry-run
tessera campaign reconcile-unclaimed-attempts --campaign-id <campaign-id> --dry-run
tessera campaign replay-bookkeeping --campaign-id <campaign-id> --stage-key <stage-key> --attempt <attempt> --reason "..." --idempotency-key <new-key>
tessera campaign report --campaign-id <campaign-id>
tessera campaign rerun --campaign-id <campaign-id>
tessera campaign results --campaign-id <campaign-id>
tessera campaign resume --campaign-id <campaign-id> --reason "..."
tessera campaign status --campaign-id <rerun-id>
tessera campaign submit --project-id <project-id> --spec <spec.json> --idempotency-key <new-key>
```
<!-- status-guide:end -->

## What the summary never shows

It shows ids, stage keys, short codes, counts, times, the budget and, to approve, the spec's
digest. It does not show:

- the content of the spec, other than which stage reads from which. To leave out a step that would
  be refused, it also reads the spec's version, cap, deadline and start time, whether it asks for a
  preflight, each stage's cost limit, whether a stage has an `evaluation` or `roles`, and whether its
  metrics are in one file. Nothing from these fields is shown, only the step that follows;
- who submitted, approved, paused or cancelled the campaign;
- reasons that people typed, or the free text of a failure;
- file paths, output, log text or credentials.

A value that is not a short code is shown as `(detail withheld)`. The JSON on stdout is the API's
own answer and follows the rules of that route. `tessera campaign get` gives the full record.

A summary explains what is recorded. It is not proof that a run happened, and an approval in it
does not mean that anything ran.

## Experiment versions

For reference only: `tessera campaign status` does not read experiments. A version of an experiment
has its own status, shown by `tessera experiments show`.

| status | meaning | next step |
|---|---|---|
| `proposed` | It waits for a decision. | Read it with `tessera experiments show`, then use `tessera experiments lock` or `tessera experiments reject`. |
| `locked` | It was accepted and cannot change. | Nothing to do. A change is a new version. |
| `rejected` | It was refused and cannot be locked. | Nothing to do. A new version can be proposed. |

## Related

- `tessera status` is another command: it gives one view of a whole project, including limits and
  provider slots. `tessera campaign status` explains campaigns and their next steps.
- [Stuck campaign detector](campaign-stuck.md): finds campaigns that need attention.
- [Campaigns](campaigns.md): the full contract of campaigns and their commands.
