# NNNN — Unscored plan: a counted run that never takes a score

## Status

Draft. The number is a placeholder and is assigned when the change lands. It builds on the
experiments and attempt ledger ADRs (0194, 0201), the plan binding draft
(`adr-NNNN-plan-binding-draft.md`) and the Trading module (`docs/trading-module-v1.md`). It adds
no schema migration.

## Context

Some studies are pre-registered and locked, but measure nothing that is ever scored: the
campaign writes one summary file, no returns and no evidence series, and has no gate stage. Such
a run must still be a counted ledger entry, so it raises the trial count of every later study.
Before this change a strict module refused the campaign (`split_evidence_missing`, and in
Trading `gate_not_bound`), because both checks assume a gate stage. Nothing stopped a later gate
or diagnostic score against such a run, and a non-gate stage could still open the plan's
one-time sealed-holdout claim.

## Decision

1. **Marker.** `scoring.unscored: true` in the module extension's `scoring` object, beside
   `gate_stage` and `gate_output`. Present only as `true`; omitted when unset, so existing plan
   digests do not move. It is plan content, so a digest is unscored for ever or never.
2. **Exclusions.** It excludes every key that describes a score (`gate_stage`, `gate_output`,
   `series`, `criteria`, `declarations`, `diagnostics`) and `sealed_holdout.claim_scope`. The six
   base scoring terms stay required by the format and are inert.
3. **Admission.** Under a module whose current locked plan is unscored, `purged_walk_forward` and
   `beat_baseline_and_null` each refuse, with `score_plan_unscored` (409), a strict campaign that
   has a gate stage, a `role: gate` binding or a stage declaring `evaluation.holdout`, or that
   does not bind the plan (`role: plan`). Otherwise the split policy must still be readable, and
   the gate-stage fold lock rules are skipped (there are no gate stages). All other admission
   checks are unchanged. These rules ride on those two required checks (Trading requires both);
   independently, the sealed-holdout claim check refuses a plan-sealed claim
   (`holdout_claim_not_planned`) while the module's current plan is unscored.
4. **No score.** In the one function that computes every score, a request naming a campaign
   whose receipt binds an unscored plan version (any status, superseded included), or whose
   module's current plan is unscored, is refused with `score_plan_unscored`, for gate and
   diagnostic, compute and record. A campaign-less diagnostic is refused while the program's
   module's current plan is unscored.

## Consequences

* An unscored run is admitted, receipted and counted with no score row.
* Writing a later scored plan version is a new pre-registration with a new digest. The old run
  never scores; `n_trials` already includes it.
* Stage `metrics` and summary files are receipt content, never gate evidence. After the unscored
  plan is superseded, a campaign-less diagnostic is caller-typed numbers bound to no run; so is
  one in a program with no module, at any time.
* Strict availability is unchanged: every input is still capped at the plan's first test day.
* Each admission check and each score reads the module's plan once more.

## Alternatives rejected

* **Reuse `gate_stage: null`.** Absent and null already mean "any gate stage may be scored", so
  null cannot also mean "nothing may be scored", and an omitted key would change meaning.
* **A core plan field.** Core already reads the module's `scoring` object without knowing the
  domain; a separate core field would split one plan property across two places.
* **Optional base terms under `unscored`.** It would change `plan_scoring_terms` for every
  module. The terms are inert, so requiring them costs only placeholder values.
* **Allow a gate stage that is never scored.** It would record test-partition metrics the study
  says it does not produce, and invite a later "just score it". A new plan version is the way to
  add one.
