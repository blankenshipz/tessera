# 0346 — Plan binding: pinned inputs, named output, score ordinal, seal before lock

## Status

Accepted; implemented. It builds on the
experiments and attempt ledger ADRs (0194, 0341) and the Trading module
(`docs/trading-module-v1.md`). It adds no schema migration.

## Context

A first gate verdict should not be open to four objections: the stage code or parameters were
not the ones the plan named; the score was taken from a different output of the scored stage;
the score was the best of several reruns under one plan; or the plan was locked before its
sealed holdout existed, so a later seal could be chosen after looking. A fifth gap was only
operational: a campaign without the plan's scored stage ran to completion and was refused only
at scoring.

## Decision

1. **Pinned inputs.** A plan may set `pinned_inputs` (name to sha256). The module's
   `gate_pinned_inputs` hook returns them beside the delisting policy, and a gate score is
   refused (`score_pinned_input_missing`) unless the final succeeded attempt of every gate
   stage, and of every stage feeding one through stage inputs, received each digest (a feeding
   stage that output a pinned digest owes only the other pins). Pins cannot be scoped to the
   scored stage alone. This proves delivery, not use.
2. **Named output.** `scoring.gate_output` names the output path whose bytes are the returns.
   Another output of the scored stage is `score_output_unbound`.
3. **Score ordinal.** Each stored gate score carries `plan_ordinal` (its position among gate
   scores under the same plan digest) and `plan_not_first`. It is derived from the append-only
   score rows in the insert's transaction, so no migration is needed, and it is kept outside
   `result_digest`, so unchanged inputs keep the same result digest. Diagnostics do not count.
   Gate computes that were attempted but not stored are recorded separately, in the
   append-only table of [ADR 0344](0344-gate-compute-record-and-score-prerequisites.md).
4. **Seal before lock.** Enabling the module refuses a LOCKED plan whose
   `sealed_holdout.snapshot` is null (`plan_holdout_not_sealed`) unless the plan states
   `sealed_holdout.seal_waiver`, a reason that excludes a snapshot and seals nothing. The check
   is at instance-config validation, so stored plans still parse.
5. **Scored stage at admission.** For a strict module with a split policy, submit and approval
   refuse a campaign without the plan's `gate_stage`, or whose scored stage does not measure the
   full lock set, with the scoring code `score_stage_not_planned` (409). This applies to every
   strict campaign under a plan naming `gate_stage`, including a diagnostic-only campaign of
   per-fold stages, which was admitted before. Delegated approval runs the same check and
   records the code as a refusal reason.

Every new plan field is omitted from the dump when unset, so existing plan digests do not move.

## Consequences

* The sealed cut must exist before the first lock, which needs vendor data first; a waiver is
  explicit and visible in the plan digest.
* Upgrade: an instance already enabled on a LOCKED plan with a null snapshot fails its next
  activation check (`config_refused:plan_holdout_not_sealed`). It must be repointed at a relock
  that names the snapshot or states a waiver, which is a new plan digest.
* The ordinal makes reruns visible; it does not prevent them.
* None of these checks inspects what stage code does with its inputs.
