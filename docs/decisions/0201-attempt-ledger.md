# 0201 — Attempt ledger and honest scoring harness

## Status

Accepted for the slice described here (an optional attempt and error-budget
ledger, a domain-neutral scoring harness, a control API, and propose-only MCP
tools). Not yet: linking experiment definitions or the ledger into campaign
specs, receipts, approvals or delegations; a desktop view. Every part is
optional: with no program created, experiment locks, campaign admission and
receipts behave exactly as they did before.

Builds on [ADR 0194](0194-experiments.md) (plan and gate experiments; each
lock is an attempt), [ADR 0192](0192-research-modules.md) (domain-neutral
Research base), and the `tessera_stats` library (ErrorBudget, deflated Sharpe,
and related moments).

## Context

ADR 0194 counts each locked experiment version as an attempt, but it left a
TODO: counting attempts across experiments for a multiple-testing correction,
and spending a reserved error budget honestly so a confirmatory test cannot
be repeated past the budget. Scoring also needed an explicit cost model, an
evidence class that is never silently pooled, and a proof that the harness
detects a planted signal and does not invent one on a null.

Campaign receipts stay on their existing read path. This slice does not edit
the receipt schema or wire the ledger into admission or delegation terms.

## Decision

### 1. An optional, domain-neutral attempt program

`tessera_control.attempt_ledger` records a program that groups experiments
and confirmatory tests. Nothing here is required. Trading may add vocabulary
(a per-turn cost and a kill rule on net Sharpe at that cost)
but does not ship a model, a real experiment, or vendor wiring. The cost and
the kill threshold are not defaults anywhere in code: they are pre-registered
in a plan (section 2).

Tables are created with the unreleased research-module migration (schema 94, reserved as 93 on its branch
on this work; they take no schema number of their own). Rows are append-only
by trigger. Ledger entries are also hash-chained.

* `research_attempt_programs`: id `rprog_*`, a frozen ErrorBudget allocation
  (always the default 10% over six tests, front-loaded 4/2/1/1/1/1; the
  caller does not choose the scheme, slices, or test index). Optional
  `module_id` and `family` labels group programs for *N*. Opening another
  program does not change the allocation of an existing one, and does not
  reset family *N*.
* `research_attempt_program_experiments`: permanent enrollment of an
  experiment (`rexp_*`) in a program. Enrollment cannot be undone, so *N*
  cannot be shrunk by dropping an experiment.
* `research_attempt_entries`: id `rattempt_*`, kinds `enroll`,
  `experiment_lock`, `confirmatory_test`, `diagnostic`, `attempt`,
  `receipt_note`, `exclusion`. Confirmatory tests spend the next reserved
  slice in front-loaded order. A confirmatory test or a generic `attempt`
  always counts toward *N*; there is no caller override. An `exclusion` is
  an owner-only, reason-required record that leaves the excluded item on
  the chain and subtracts it from *N* at read time.
* `research_attempt_enrollment_proposals`: id `renroll_*`, a pending
  enrollment that does not take effect until the instance owner approves it.
* `research_attempt_program_scores`: id `rscore_*`, computed scores. Recording
  a score does not spend a slice.

Per-experiment attempts stay sourced from locked
`experiment_definition_versions` (ADR 0194). Cross-experiment *N* is
computed over the program's family: every program that shares an enrolled
experiment, a `family` label, or a `module_id`. *N* is the locked-version
count over every experiment in that family (each lock counted once), plus
`confirmatory_test` and `attempt` entries on any family program, minus
owner exclusions. Experiment-lock ledger rows are not added a second time.
Deflated Sharpe uses this family *N* via `tessera_stats`.

An optional hook on an experiment lock appends an `experiment_lock` entry
when that experiment is enrolled; it is a no-op otherwise, so lock behaviour
is unchanged until a program enrolls the experiment. Those entries are
deduped by `version_id`, so a later lock of identical content is still
chained.

Identity and scope are checked inside the ledger functions, not only at the
HTTP layer. Creating a program, enrolling, spending, excluding, and
recording a non-budget entry require the instance owner; proposals require
`experiments:propose`.

`record_run_attempt` is a library hook for a later linkage slice
(the experiments-linkage slice). After a Trading run is admitted, that
slice should call it so the run is recorded as a counting `attempt` on
every program that enrolls the experiment or names the module. This slice
does not read or write campaign specs, receipts, approvals, or delegations.

Campaign receipts, when a ledger entry names a campaign, are read only
through `load_verified_receipt`. This module does not import or write
`campaign_receipts`.

### 2. Honest scoring harness

`tessera_control.scoring_harness` scores a provided series of period gross
returns and turnovers under an explicit basis-points-per-turn cost model.
`net_sharpe` is annualised (the per-period ratio times
`sqrt(periods_per_year)`, default 252). Results are tagged `replay` (the
default), `revised` or `live` (only for a clock-sealed forward run) and those
classes cannot be pooled. Intervals use a moving-block bootstrap. A planted-signal battery and
random-label / trivial-rule nulls show that the harness detects real edge and
does not invent it. Dated-row cuts use a plain mapping interface (`known_at`,
`event_time`, `entity`, `field`, …) and do not depend on the connectors kit.

A `gate` score (the default role) is bound to the locked plan and a verified
receipt (`score_terms`): it names a `campaign_id` whose receipt verifies; its
cost, kill threshold, evidence class, annualisation and bootstrap
(`n_resamples`, `seed`) are the `scoring` terms
of the pinned module's locked plan (a request may omit them or repeat them
exactly; a different value is refused with `score_terms_differ_from_plan`; a
campaign with no module or plan terms gets `scoring_terms_missing`); its
returns must be an output of that receipt (`score_output_unbound`: the output
file is the canonical JSON of the returns list, and its sha256 is
`periods_digest`; `score_terms.periods_bytes` gives those bytes, with both
numbers as floats so an integer `0` is written `0.0`, and a Trading stage
writes them with `tessera_trading.write_periods_output`); its series is the plan's
`scoring.series`: under `reference_adjusted` every period carries `reference_return` and
`reference_scale` (else `score_series_incomplete`), the scorer scores
`gross_return - reference_scale * reference_return` and costs only the book's turnover, and
the bound output is the five-key form of those bytes; under an absolute plan a period carrying
either field is refused (`score_series_unplanned`); each of the plan's `scoring.criteria`
needs its per-period series in `evidence_series` (else `score_evidence_missing`; a series the
plan does not declare, or any series under a plan with no criteria or on a diagnostic, is
`score_evidence_unplanned`), with exactly the returns' periods in order
(`score_evidence_misaligned`), and its `series_digest` (the name is in the bytes) must be an
output of the same attempt as the returns (`score_evidence_unbound`); the scorer bootstraps
each series with the plan's level, block length, resamples and seed, the result is `killed`
when the net-Sharpe rule or any criterion fires, and the binding names each series digest
under `evidence` (the framework sees one number per period; it does not prove how each value
was computed); and the planted-signal and null battery must pass under the
plan's own terms (`honesty_battery_failed`). The plan digest is part of the
score's `input_digest`. A `diagnostic` score may choose its own terms and is
never gate evidence.

### 3. Control API and propose-only MCP tools

The control API is at `/attempt-programs`. It stays off `/experiments`, which
names experiment definitions (types such as `plan` and `gate`; list filters
are `?type=` in the unified naming). Enrollment refers to an experiment by
id (`rexp_*`), so it stays compatible if definition routes move under
`/experiments`.

Pydantic request models validate bodies. Refusals that carry a stable code
return HTTP 409 with `code` and `detail`. Documented codes include
`budget_exhausted`, `slice_already_spent`, `already_enrolled`,
`enrollment_already_pending`, `enrollment_not_pending`,
`experiment_not_enrolled`, `receipt_missing`, `ledger_chain_broken`,
`exclusion_not_found`, `already_excluded`, and `reason_required`.
`slice_already_spent` remains a trigger-level guard if a slice is written
twice; callers no longer pick a `test_index`.

Who may do what:

* **Read** programs, attempts, budget status and scores: a human of the
  instance, or an agent with `experiments:read`.
* **Propose** an enrollment or a score: a human of the instance, or an agent
  with `experiments:propose`. A proposal does not enroll or spend.
* **Create a program, enroll directly, approve or reject an enrollment,
  spend a reserved test, exclude a counted attempt, or record a non-budget
  ledger entry:** only the instance owner (the owner's `human_session`, or
  the root owner credential labelled `desktop-owner`). There is no
  delegation rule and no decide-delegated scope in this slice. Exclusions
  are posted at `POST /attempt-programs/{id}/exclusions`.

MCP tools reuse `experiments:read` and `experiments:propose`. They are
`tessera_attempt_programs_list`, `tessera_attempt_program_status`,
`tessera_attempt_budget`, `tessera_attempts_list`, `tessera_attempt_status`,
`tessera_attempt_scores_list`, `tessera_attempt_score_status`,
`tessera_attempt_enroll_propose`, and `tessera_attempt_score_propose`. There
is no tool that spends, enrolls, locks, or excludes.

## What this does not do

* It does not bind programs or scores on a campaign spec, receipt, approval
  or delegation. `record_run_attempt` is the hook that later slice should
  call after admission; this slice does not wire it.
* It does not add `attempt_rule` or any new credential scope.
* It does not change published JSON Schemas, or existing spec, terms or
  receipt digests.
* It does not ship a predictor, a private experiment, or a desktop page.

## Consequences

Operators can count attempts across a family of programs and refuse a
confirmatory test past the reserved ErrorBudget, with scores that state
their cost and evidence class. A new program in the same family does not
reset *N*. Agents can inspect the ledger and propose enrollments or scores;
they cannot spend the budget, exclude an attempt, or lock an experiment.
Ledger paths stay at `/attempt-programs`, next to the unified `/experiments`
surface.
