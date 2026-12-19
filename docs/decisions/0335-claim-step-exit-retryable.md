# ADR 0335: A runtime exit at the begin-once claim is retryable custody-channel infrastructure

## Status

Accepted. Control only. Amends [ADR 0300](0300-salad-exit-before-custody.md) and
[ADR 0315](0315-salad-start-up-and-custody-channel-failures-retryable.md) by adding one exit rule
that maps to ADR 0315's existing class `infra_salad_custody_unavailable`.

No control schema change, no migration, no guardian, executor or runtime change, no setting, no
new failure class, no digest change.

## Upgrade, mixed versions and rollback

- **Restart.** Control only.
- **Mixed versions.** The rule reads fields the executor already records on the guardian final
  and the live receipt. If a field is missing (an older guardian or executor), the rule does not
  apply and the exit stays permanent, as it was before this ADR.
- **Rollback.** Restart the previous control. Attempts already classed keep their recorded
  class.

## Context

In run f-06 (2026-12-18) the GPU runtime printed `failed / custody / step claim` and exited 1.
The begin-once claim failed: the guardian answered 401 `workload_rejected` during a slow patch
of the Salad API.

In `workloads/gpu_runtime_v1/runtime.py`, the stage entry runs only inside `_run_claimed`,
after a successful claim. A failed claim raises `Failure("custody")` outside the reporting
`try`, so the runtime prints its status line and exits 1 without sending a failure report.

The guardian had already committed `begun=1`, so the receipt's `custody_work_begun` was true.
That is consistent with a lost reply followed by a refused keyed replay. As a result:

- ADR 0300's exit-before-custody rule missed, because it needs `custody_work_begun` to be
  false.
- None of the guardian-side rules applied (ADR 0227 read failures and safety stop, ADR 0293
  late guardian, ADR 0224/0264 move).

So the attempt fell through to `failed_permanent` / `salad_container_exited_nonzero`, although
the stage's own code never ran.

## Decision

`campaign_provider_salad._runtime_exit_at_claim` classifies such an attempt as
`failed_transient` / `infra_salad_custody_unavailable`. It is retried within
`retry.infra_retries`, and settlement is unchanged. The rule applies when the events record
names a non-zero exit and every condition below holds.

Guardian final:

- The frame is closed (`stopped` or `reconciled`).
- The first stop cause (`stop_cause`, else `reason`) is `container_exited_nonzero` or
  `control_cancel`.
- The final is not the guardian's own move record.
- The closed events record was read and names exactly one machine.
- Its non-zero exit codes are exactly `[1]` or `[1, 143]`.

`allocation_changed` and a later `1` are excluded, because a restarted container would hide
the first run's history.

Guardian refusal:

- The receipt's `guardian_last_workload_refusal` is on an explicit allow-list of codes that can
  only mean the claim was not granted for a reason on the guardian's side:
  - `workload_rejected` (binding, identity, heartbeat or deadline refusal);
  - `custody_transient` (a transient custody refusal);
  - `provider_unknown` and `service_deadline` (begin-once's own transient provider read failure
    or timeout, ADR 0336).

  Every other code keeps the exit permanent. In particular:
  - `operation_consumed`: a second begin was attempted, so the first may have run the stage;
  - `internal`, `exposure_fenced`, `provider_identity_changed`, `assignment_missing`;
  - `invalid_code`, and any unknown or malformed token.

Nothing past the claim, all of:

- no `workload_exit_code` (no failure report);
- no `output_retained`, `retained_before_move` or `start_failure`;
- no `output_stall` record (no output call was answered late, cut off or refused for content);
- no input range served (`input_pull.served` is 0, or there is no pull record);
- no `input_verification_failed`;
- no receipt output, passed status or output digest, and zero output bytes.

Container-log tail:

- The tail holds at least one runtime status line.
- Every status line is `failed` / `custody` / step `claim` with no `exit_code`.

The tail is untrusted, so it only narrows the guardian's record. Any of these keeps the exit
permanent:

- an `entry` or `entry_timeout` line;
- a `retained` line;
- another step (`output_plan`, `manifest`, `chunk`, `upload`);
- another reason;
- no status line at all.

Precedence: these rules are more specific and decide first, each keeping its own class:

- identity timeout (ADR 0315);
- guardian read failures, safety stop and late guardian (ADR 0227, 0293);
- exit before custody (ADR 0300);
- provider move (ADR 0224, 0264).

This rule runs immediately before the permanent `salad_container_exited_nonzero` fallthrough.

## Consequences

- A claim refused or lost on the guardian's side no longer ends the campaign. The attempt is
  still charged, and it still counts as a charged failed attempt in the gate metric.
- A claim failure that left no guardian refusal on record (for example, a pure transport
  timeout with no refusal) stays permanent. This is deliberate: the rule needs the guardian's
  own word that it refused a call.
- A workload cannot use the rule to retry its own failure. The stage's code runs only after a
  successful claim, and any later step leaves a different status line or a guardian record
  (output plan, input served, failure report) that vetoes the rule. The infra retry bound still
  caps the attempts.
